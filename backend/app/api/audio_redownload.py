"""Review and enqueue one-time replacements without changing source preferences."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.workspace import TokenInput
from app.database import get_db
from app.models import (
    AppSetting,
    DownloadJob,
    PlaylistSyncTrack,
    Track,
    YoutubePlaylistSync,
)
from app.schemas import AudioQuality
from app.services.audio_files import saved_format
from app.services.download_preferences import audio_options
from app.services.download_queue import dispatch, reserve
from app.services.workspace_plans import (
    fingerprint,
    get_plan,
    plan_key,
    save_plan,
    update_plan,
)
from app.services.ytdlp_service import AUDIO_FORMATS

router = APIRouter(prefix="/workspace/redownload", tags=["workspace"])


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    audio_format: Literal["mp3", "flac", "m4a", "aac", "ogg"]
    audio_quality: AudioQuality
    library: bool = False
    sync_ids: list[PositiveInt] = Field(default_factory=list, max_length=500)
    track_ids: list[PositiveInt] = Field(default_factory=list, max_length=500)
    sync_track_ids: list[PositiveInt] = Field(default_factory=list, max_length=500)
    force: bool = False

    @model_validator(mode="after")
    def targets(self):
        if not (self.library or self.sync_ids or self.track_ids or self.sync_track_ids):
            raise ValueError("再取得する曲または同期を選択してください")
        if self.library and self.track_ids or self.sync_ids and self.sync_track_ids:
            raise ValueError("範囲指定と個別指定は同時に使えません")
        return self


def _candidates(db, selection):
    if selection.library or selection.track_ids:
        query = db.query(Track, DownloadJob).outerjoin(
            DownloadJob, DownloadJob.youtube_id == Track.youtube_id
        )
        if not selection.library:
            query = query.filter(Track.id.in_(selection.track_ids))
        for track, job in query.order_by(Track.id):
            yield "library", track, job
    if selection.sync_ids or selection.sync_track_ids:
        query = db.query(PlaylistSyncTrack).join(YoutubePlaylistSync)
        if selection.sync_ids:
            query = query.filter(PlaylistSyncTrack.playlist_sync_id.in_(selection.sync_ids))
        else:
            query = query.filter(PlaylistSyncTrack.id.in_(selection.sync_track_ids))
        for track in query.order_by(PlaylistSyncTrack.id):
            yield "sync", track, track


def _review(db, selection):
    options = audio_options(db, selection.audio_format, selection.audio_quality)
    targets, identities = [], []
    same = excluded = unknown = existing = lower = fallback_lower = 0
    for kind, track, job in _candidates(db, selection):
        fmt = saved_format(track)
        if (
            not track.file_path
            or not track.youtube_id
            or fmt not in AUDIO_FORMATS
            or (kind == "sync" and track.excluded)
            or (job and job.status not in ("complete", "failed"))
        ):
            excluded += 1
            continue
        if (
            not selection.force
            and fmt == options["audio_format"]
            and (fmt == "flac" or track.file_quality == options["audio_quality"])
        ):
            same += 1
            continue
        if not track.file_quality and fmt != "flac":
            unknown += 1
        if (track.file_quality or "").isdigit() and fmt != "flac":
            rate = int(track.file_quality)
            for_fallback = fmt == options.get("flac_fallback")
            target = options["flac_fallback_quality"] if for_fallback else options["audio_quality"]
            if target.isdigit() and int(target) < rate:
                if for_fallback:
                    fallback_lower += 1
                elif fmt == options["audio_format"]:
                    lower += 1
        existing += track.file_size_bytes or 0
        identities.append(
            (
                kind,
                track.id,
                track.youtube_id,
                track.title,
                track.file_path,
                track.file_size_bytes,
                fmt,
                track.file_quality,
                track.fallback_from,
                job.id if job else None,
                job.celery_task_id if job else None,
                job.status if job else None,
                track.playlist_sync_id if kind == "sync" else None,
            )
        )
        targets.append((kind, track, job))
    summary = {
        "options": options,
        "redownload_count": len(targets),
        "library_count": sum(kind == "library" for kind, _, _ in targets),
        "existing_bytes": existing,
        "unknown_quality_count": unknown,
        "same_count": same,
        "excluded_count": excluded,
        "lower_quality_count": lower,
        "fallback_lower_quality_count": fallback_lower,
        "examples": [track.title for _, track, _ in targets[:3]],
    }
    return summary, targets, fingerprint([summary, identities])


@router.post("/preview")
def preview(selection: Selection, db: Session = Depends(get_db)):
    summary, targets, digest = _review(db, selection)
    token = None
    if targets:
        token, _ = save_plan(
            db,
            "redownload",
            {
                "selection": selection.model_dump(),
                "fingerprint": digest,
            },
        )
    return {"token": token, **summary}


def _reserve(db, targets, options):
    tasks = []
    for kind, track, job in targets:
        if job is None:
            # URL registrations can have been removed while keeping the media.
            job = DownloadJob(youtube_id=track.youtube_id, title=track.title)
            db.add(job)
        job.audio_request = {"track_id": track.id, "options": options}
        tasks.append((kind, job, reserve(job)))
    db.flush()
    return [(kind, job.id, task_id) for kind, job, task_id in tasks]


@router.post("/apply")
def apply(payload: TokenInput, db: Session = Depends(get_db)):
    # Claim a write transaction *before* rechecking the rows. This also
    # serializes distinct previews that would otherwise enqueue the same song.
    db.query(AppSetting).filter(AppSetting.key == plan_key("redownload", payload.token)).update(
        {"value": AppSetting.value}, synchronize_session=False
    )
    try:
        db.expire_all()
        row, plan = get_plan(db, payload.token, "redownload")
        if plan.get("complete"):
            return plan["result"]
        summary, targets, digest = _review(db, Selection.model_validate(plan["selection"]))
        if digest != plan["fingerprint"] or not targets:
            raise HTTPException(409, "対象曲または設定が変わりました。もう一度確認してください")
        tasks = _reserve(db, targets, summary["options"])
        plan.update(complete=True, result={"queued": len(tasks), "dispatch_errors": 0})
        update_plan(db, row, plan)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "対象曲が変わりました。もう一度確認してください")
    finally:
        if db.in_transaction():
            db.rollback()
    failures = dispatch(db, tasks)
    if failures:
        plan["result"] = {"queued": len(tasks) - failures, "dispatch_errors": failures}
        update_plan(db, row, plan)
        db.commit()
    return plan["result"]
