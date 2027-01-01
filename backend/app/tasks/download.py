from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import redis as redis_lib
import sqlalchemy.exc
import yt_dlp

from app.config import settings
from app.database import SessionLocal
from app.models import DownloadJob, Track, UrlSource, PlaylistTrack
from app.services import ytdlp_service, youtube_rate
from app.tasks.youtube_wait import defer, retry_refused
from app.services.notification import notify
from app.tasks.celery_app import celery_app
from app.services.audio_files import existing_directory, publish_audio
from app.services.download_preferences import audio_options, processing_options
from app.services.download_queue import dispatch, reserve
from app.services.task_lease import check_lease, exclusive_task

_redis = redis_lib.from_url(settings.redis_url, decode_responses=True)


def _download_base_path(source: UrlSource | None) -> Path:
    manual_dir_name = "manual"
    if not source:
        return settings.downloads_path / manual_dir_name

    if source.url_type in ("playlist", "channel"):
        name = source.title or f"source-{source.id}"
    else:
        name = manual_dir_name

    safe_name = yt_dlp.utils.sanitize_filename(name, restricted=True) or manual_dir_name
    return settings.downloads_path / safe_name


@celery_app.task(name="app.tasks.download.resolve_url", bind=True, max_retries=2, acks_late=True)
@exclusive_task(lambda: _redis, "url-source")
def resolve_url(self, url_source_id: int) -> None:
    db = SessionLocal()
    try:
        source = db.get(UrlSource, url_source_id)
        if not source:
            return

        with youtube_rate.access(db):
            entries = ytdlp_service.resolve_url(source.url)

        # Update url_type and title from first resolved entry
        if entries:
            source.url_type = entries[0].get("url_type", "video")
            if len(entries) > 1:
                source.url_type = "playlist"
            source.title = entries[0].get("playlist_title") or entries[0].get("title")
        source.last_synced = datetime.now(timezone.utc)
        db.commit()

        new_jobs: list[DownloadJob] = []
        for entry in entries:
            youtube_id = entry["id"]
            # INSERT OR IGNORE semantics: skip if already exists
            existing = db.query(DownloadJob).filter_by(youtube_id=youtube_id).first()
            if existing:
                # A completed job is not proof that its library file still
                # exists: users can delete the Track independently.
                if existing.status == "complete" and db.query(Track).filter_by(youtube_id=youtube_id).first() is None:
                    existing.url_source_id = url_source_id
                    existing.audio_request = None
                    reserve(existing)
                    new_jobs.append(existing)
                continue

            job = DownloadJob(
                url_source_id=url_source_id,
                youtube_id=youtube_id,
                title=entry.get("title"),
                status="pending",
            )
            reserve(job)
            db.add(job)
            db.flush()
            new_jobs.append(job)

        tasks = [("library", job.id, job.celery_task_id) for job in new_jobs]
        db.commit()
        dispatch(db, tasks)

    except youtube_rate.WaitForYouTube as exc:
        db.rollback()
        defer(self, exc)
    except youtube_rate.YouTubeRefused as exc:
        db.rollback()
        raise self.retry(exc=exc, countdown=min(exc.seconds, 900))
    except sqlalchemy.exc.SQLAlchemyError as exc:
        db.rollback()
        notify(
            "notify_on_db_error",
            "DB障害",
            f"URL解決タスク (url_source_id={url_source_id}) でDB障害が発生しました\n```{str(exc)[:300]}```",
            0xFEE75C,
        )
        raise self.retry(exc=exc, countdown=60)
    except Exception as exc:
        db.rollback()
        raise self.retry(exc=exc, countdown=60)
    finally:
        db.close()


def _retry_current_download(self, job_id):
    # The previous attempt may still hold its short publication lease.
    if self.request.id:
        with SessionLocal() as db:
            job = db.get(DownloadJob, job_id)
            if job and job.status == "pending" and job.celery_task_id == self.request.id:
                raise self.retry(countdown=2)


@celery_app.task(
    name="app.tasks.download.download_track", bind=True, max_retries=3,
    acks_late=True,
)
@exclusive_task(lambda: _redis, "download-job", on_busy=_retry_current_download)
def download_track(self, job_id: int) -> None:
    db = SessionLocal()
    attempt_id = None
    try:
        job = db.get(DownloadJob, job_id)
        if not job or job.status in ("complete", "skipped"):
            return
        if self.request.id and job.celery_task_id and self.request.id != job.celery_task_id:
            return
        attempt_id = job.celery_task_id or self.request.id
        source = db.get(UrlSource, job.url_source_id) if job.url_source_id else None
        track = db.query(Track).filter_by(youtube_id=job.youtube_id).first()
        request = job.audio_request
        if request and (not track or track.id != request["track_id"]):
            db.delete(job)
            db.commit()
            return
        # Keep a per-song quality selection when reprocessing a saved file.
        if request:
            media = request["options"]
        elif track and track.file_quality and track.file_format:
            media = audio_options(db, track.file_format, track.file_quality)
        else:
            media = audio_options(db, source.audio_format if source else "mp3",
                                  source.audio_quality if source else "192")
        base = existing_directory(track, _download_base_path(source))
        base.mkdir(parents=True, exist_ok=True)
        youtube_id = job.youtube_id
        previous_id = track.id if track else None
        with ExitStack() as cleanup:
            with youtube_rate.access(db, download=True, wait_seconds=12):
                claimed = db.query(DownloadJob).filter(
                    DownloadJob.id == job_id, DownloadJob.youtube_id == youtube_id,
                    DownloadJob.celery_task_id == job.celery_task_id,
                    DownloadJob.status.in_(("pending", "downloading", "failed")),
                ).update({
                    "status": "downloading", "celery_task_id": attempt_id,
                    "started_at": datetime.now(timezone.utc),
                }, synchronize_session=False)
                if not claimed:
                    db.rollback()
                    return
                db.commit()

                def progress_hook(d: dict) -> None:
                    if d.get("status") == "downloading":
                        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 1
                        downloaded = d.get("downloaded_bytes", 0)
                        pct = round(downloaded / total * 100, 1)
                        _redis.setex(f"job:{job_id}:progress", 300, pct)

                for orphan in base.glob(f".lmp-job-{job_id}-*"):
                    if orphan.is_dir() and not orphan.is_symlink():
                        shutil.rmtree(orphan)
                staging = Path(cleanup.enter_context(TemporaryDirectory(prefix=f".lmp-job-{job_id}-", dir=base)))
                metadata = ytdlp_service.download_track(
                    youtube_id=youtube_id, **media, **processing_options(db),
                    progress_hook=progress_hook, base_path=staging,
                )
            check_lease()
            db.rollback()
            # Serialize publication with cancel/delete and discard obsolete attempts.
            claimed = db.query(DownloadJob).filter(
                DownloadJob.id == job_id, DownloadJob.youtube_id == youtube_id,
                DownloadJob.celery_task_id == attempt_id, DownloadJob.status == "downloading",
            ).update({"status": "complete"}, synchronize_session=False)
            if not claimed:
                db.rollback()
                return
            job = db.get(DownloadJob, job_id)
            track = db.query(Track).filter_by(youtube_id=youtube_id).first()
            if previous_id is not None and (not track or track.id != previous_id):
                db.delete(job)
                db.commit()
                return
            if not track:
                track = Track(youtube_id=youtube_id)
                db.add(track)
            metadata.setdefault("file_format", media["audio_format"])
            _redis.delete(f"job:{job_id}:progress")
            with publish_audio(db, track, metadata, staging):
                for key, value in metadata.items():
                    if key == "youtube_id":
                        continue
                    if previous_id and key in ("title", "artist", "album", "thumbnail_path"):
                        continue
                    setattr(track, key, value)
                db.flush()
                if job.url_source_id:
                    link = db.get(PlaylistTrack, (job.url_source_id, track.id))
                    if not link:
                        db.add(PlaylistTrack(url_source_id=job.url_source_id, track_id=track.id))
                job.status = "complete"
                job.audio_request = None
                job.progress_pct = 100.0
                job.finished_at = datetime.now(timezone.utc)
                job.error_message = None
                check_lease()
                db.commit()

        notify(
            "notify_on_download_complete", "ダウンロード完了",
            f"**{job.title or job.youtube_id}**", 0x57F287,
        )
    except youtube_rate.WaitForYouTube as exc:
        db.rollback()
        defer(self, exc)
    except sqlalchemy.exc.SQLAlchemyError as exc:
        db.rollback()
        notify(
            "notify_on_db_error",
            "DB障害",
            f"ダウンロードタスク (job_id={job_id}) でDB障害が発生しました\n```{str(exc)[:300]}```",
            0xFEE75C,
        )
        raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))
    except Exception as exc:
        db.rollback()
        job = db.get(DownloadJob, job_id)
        if not job or job.celery_task_id != attempt_id or job.status in ("complete", "skipped"):
            return
        if isinstance(exc, youtube_rate.YouTubeRefused) and self.request.retries < self.max_retries:
            retry_refused(self, db, job, exc)
            return
        job.status = "failed"
        job.error_message = str(exc)[:500]
        job.finished_at = datetime.now(timezone.utc)
        try:
            db.commit()
        except Exception:
            db.rollback()
        notify(
            "notify_on_download_failed",
            "ダウンロード失敗",
            f"**{job.title or job_id}**\n```{str(exc)[:300]}```",
            0xED4245,
        )
        raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))
    finally:
        db.close()
