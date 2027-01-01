"""Celery tasks that re-process already-downloaded library content."""
from app.database import SessionLocal
from app.models import AppSetting, DownloadJob, PlaylistSyncTrack, Track
from app.services.download_preferences import audio_options
from app.services.download_queue import dispatch, reserve
from app.services.ytdlp_service import VIDEO_FORMATS
from app.tasks.celery_app import celery_app


@celery_app.task(name="app.tasks.maintenance.requeue_silence_trim_changed")
def requeue_silence_trim_changed() -> None:
    """Re-download every completed audio track from YouTube so the
    currently configured silence-trim seconds get applied (the ffmpeg
    filter only runs at download time, not against already-saved files).
    Video tracks are skipped since the filter never applies to them.
    """
    from app.tasks.sync_playlist import enqueue_playlist_track

    db = SessionLocal()
    try:
        jobs = db.query(DownloadJob, Track).join(
            Track, DownloadJob.youtube_id == Track.youtube_id,
        ).filter(DownloadJob.status == "complete").all()
        attempts = []
        for job, track in jobs:
            if track.file_format in VIDEO_FORMATS:
                continue
            attempts.append(("library", job.id, reserve(job)))
        db.commit()
        dispatch(db, attempts)

        sync_tracks = db.query(PlaylistSyncTrack).filter_by(status="complete", excluded=False).all()
        sync_tracks_to_requeue = [t for t in sync_tracks if t.file_format not in VIDEO_FORMATS]
        for track in sync_tracks_to_requeue:
            if track.file_quality and track.file_format:
                track.audio_request = {
                    "track_id": track.id,
                    "options": audio_options(db, track.file_format, track.file_quality),
                }
            track.status = "pending"
        if sync_tracks_to_requeue:
            db.commit()

        for track in sync_tracks_to_requeue:
            enqueue_playlist_track(db, track)
    finally:
        db.close()


@celery_app.task(name="app.tasks.maintenance.retrim_existing_silence_locally")
def retrim_existing_silence_locally() -> None:
    """Re-apply the currently configured (smaller) silence-trim seconds directly
    to already-downloaded audio files in place, with no redownload from YouTube.
    Safe only when trim seconds were decreased: the now-qualifying short silence
    is still physically present at the edges of the local file, since it was
    never removed under the previous (larger) setting.
    """
    from app.tasks.scheduler import DEFAULTS
    from app.services.ytdlp_service import retrim_audio_file

    db = SessionLocal()
    try:
        start_row = db.get(AppSetting, "silence_trim_start_secs")
        end_row = db.get(AppSetting, "silence_trim_end_secs")
        start_secs = float(start_row.value if start_row else DEFAULTS["silence_trim_start_secs"])
        end_secs = float(end_row.value if end_row else DEFAULTS["silence_trim_end_secs"])
        ffmpeg_threads_row = db.get(AppSetting, "ffmpeg_threads")
        ffmpeg_threads = int(ffmpeg_threads_row.value if ffmpeg_threads_row else DEFAULTS["ffmpeg_threads"])
        ffmpeg_memory_row = db.get(AppSetting, "ffmpeg_memory_limit_mb")
        ffmpeg_memory_limit_mb = int(ffmpeg_memory_row.value if ffmpeg_memory_row else DEFAULTS["ffmpeg_memory_limit_mb"])
        ffmpeg_concurrency_row = db.get(AppSetting, "celery_worker_concurrency")
        ffmpeg_concurrent_processes = int(
            ffmpeg_concurrency_row.value if ffmpeg_concurrency_row else DEFAULTS["celery_worker_concurrency"]
        )

        jobs = db.query(DownloadJob).filter(DownloadJob.status == "complete").all()
        for job in jobs:
            track = db.query(Track).filter_by(youtube_id=job.youtube_id).first()
            if not track or track.file_format in VIDEO_FORMATS:
                continue
            new_size = retrim_audio_file(
                track.file_path,
                track.file_format,
                start_secs,
                end_secs,
                ffmpeg_threads,
                ffmpeg_memory_limit_mb,
                ffmpeg_concurrent_processes,
                **({"audio_quality": track.file_quality} if track.file_quality else {}),
            )
            if new_size is not None:
                track.file_size_bytes = new_size
                track.file_bitrate_kbps = None

        sync_tracks = db.query(PlaylistSyncTrack).filter(PlaylistSyncTrack.status == "complete").all()
        for track in sync_tracks:
            if not track.file_path or track.file_format in VIDEO_FORMATS:
                continue
            new_size = retrim_audio_file(
                track.file_path,
                track.file_format,
                start_secs,
                end_secs,
                ffmpeg_threads,
                ffmpeg_memory_limit_mb,
                ffmpeg_concurrent_processes,
                **({"audio_quality": track.file_quality} if track.file_quality else {}),
            )
            if new_size is not None:
                track.file_size_bytes = new_size
                track.file_bitrate_kbps = None

        db.commit()
    finally:
        db.close()


@celery_app.task(name="app.tasks.maintenance.purge_removed_tracks")
def purge_removed_tracks():
    from app.services.sync_history import purge_removed
    db=SessionLocal()
    try:return purge_removed(db)
    finally:db.close()
