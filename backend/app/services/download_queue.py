"""Persist attempt IDs before publishing messages to fast Celery workers."""

from datetime import datetime, timezone
from uuid import uuid4

from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from app.models import DownloadJob, PlaylistSyncTrack


def reserve(job):
    task_id = job.celery_task_id = str(uuid4())
    job.status = "pending"
    job.started_at = None
    job.error_message = None
    now = datetime.now(timezone.utc)
    if isinstance(job, DownloadJob):
        job.created_at = now
        job.progress_pct = 0
        job.finished_at = None
    else:
        job.added_at = now
    return task_id


def _fail_unpublished(db, tasks):
    # Attempt IDs are unique UUIDs and change on every retry. Only fail the
    # attempts which remain pending, even if a user retried during an outage.
    failures = 0
    for kind, model in (("sync", PlaylistSyncTrack), ("library", DownloadJob)):
        ids = [task_id for group, _, task_id in tasks if group == kind]
        for start in range(0, len(ids), 500):
            failures += (
                db.query(model)
                .filter(
                    model.celery_task_id.in_(ids[start : start + 500]),
                    model.status == "pending",
                )
                .update(
                    {
                        "status": "failed",
                        "error_message": "ダウンロードをキューに登録できませんでした",
                    },
                    synchronize_session=False,
                )
            )
    db.commit()
    return failures


def dispatch(db, tasks):
    """Publish committed attempts, marking only undelivered current attempts failed."""
    from app.tasks.download import download_track
    from app.tasks.sync_playlist import download_playlist_sync_track

    failures = 0
    for index, (kind, record_id, task_id) in enumerate(tasks):
        is_sync = kind == "sync"
        task = download_playlist_sync_track if is_sync else download_track
        try:
            options = {"kwargs": {"manual": True}} if is_sync else {}
            task.apply_async(args=[record_id], task_id=task_id, retry=False, **options)
        except (OperationalError, RedisError, ConnectionError, TimeoutError):
            # Retrying a dead broker for every song could hang the entire batch.
            db.rollback()
            return failures + _fail_unpublished(db, tasks[index:])
        except Exception:
            db.rollback()
            failures += _fail_unpublished(db, [tasks[index]])
    return failures
