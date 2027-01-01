"""Delay a YouTube task without losing its attempt ID or consuming failure retries."""

from datetime import datetime, timezone

from celery.exceptions import Reject, Retry

from app.models import DownloadJob


def defer(task, wait):
    # Task.retry() increments retries. A song waiting for the previous one may
    # legitimately be rescheduled many times before making its first request.
    request = task.request
    if request.called_directly or request.is_eager:
        raise wait
    delay = min(wait.seconds, 900)  # Recheck long pauses before broker visibility expiry.
    signature = task.signature_from_request(countdown=delay, retries=request.retries)
    try:
        # Publishing at the regular task priority could put this message
        # behind thousands of other downloads waiting for the same slot.
        signature.apply_async(priority=0)
    except Exception as exc:
        raise Reject(exc, requeue=True) from exc
    raise Retry(when=delay, sig=signature)


def retry_refused(task, db, record, exc):
    """Return an interrupted download to pending, unless it was canceled meanwhile."""
    model = type(record)
    now = datetime.now(timezone.utc)
    fields = {"status": "pending", "error_message": None, "started_at": None}
    if model is DownloadJob:
        fields.update(created_at=now, progress_pct=0.0)
    else:
        fields.update(added_at=now)
    changed = (
        db.query(model)
        .filter(
            model.id == record.id,
            model.status == "downloading",
            model.celery_task_id == record.celery_task_id,
        )
        .update(fields, synchronize_session=False)
    )
    if not changed:
        db.rollback()
        return
    db.commit()
    raise task.retry(exc=exc, countdown=min(exc.seconds, 900))
