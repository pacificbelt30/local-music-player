from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.models import DownloadJob


def _make_job(**kwargs) -> DownloadJob:
    defaults = {
        "youtube_id": "abc123",
        "status": "pending",
        "progress_pct": 0.0,
    }
    defaults.update(kwargs)
    return DownloadJob(**defaults)


def test_list_queue_empty(client):
    resp = client.get("/api/v1/queue")
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_queue(client, db):
    db.add(_make_job())
    db.commit()
    resp = client.get("/api/v1/queue")
    assert resp.status_code == 200
    assert len(resp.json()) == 1


def test_list_queue_filter_status(client, db):
    db.add(_make_job(youtube_id="yt1", status="pending"))
    db.add(_make_job(youtube_id="yt2", status="complete"))
    db.add(_make_job(youtube_id="yt3", status="failed"))
    db.commit()
    resp = client.get("/api/v1/queue?status=pending")
    assert resp.status_code == 200
    assert len(resp.json()) == 1
    assert resp.json()[0]["status"] == "pending"


def test_list_queue_filter_multiple_statuses(client, db):
    db.add(_make_job(youtube_id="yt1", status="pending"))
    db.add(_make_job(youtube_id="yt2", status="complete"))
    db.add(_make_job(youtube_id="yt3", status="failed"))
    db.commit()
    resp = client.get("/api/v1/queue?status=pending,failed")
    assert resp.status_code == 200
    assert len(resp.json()) == 2


def test_cancel_job_not_found(client):
    resp = client.delete("/api/v1/queue/999")
    assert resp.status_code == 404


def test_cancel_job(client, db):
    job = _make_job()
    db.add(job)
    db.commit()
    db.refresh(job)
    resp = client.delete(f"/api/v1/queue/{job.id}")
    assert resp.status_code == 204


def test_cancel_job_with_celery_task(client, db):
    job = _make_job(celery_task_id="celery-task-abc", status="downloading")
    db.add(job)
    db.commit()
    db.refresh(job)
    with patch("app.tasks.celery_app.celery_app.control") as mock_ctrl:
        resp = client.delete(f"/api/v1/queue/{job.id}")
    assert resp.status_code == 204
    mock_ctrl.revoke.assert_called_once_with("celery-task-abc", terminate=True)


def test_retry_job_not_found(client):
    resp = client.post("/api/v1/queue/999/retry")
    assert resp.status_code == 404


def test_retry_job_invalid_status_pending(client, db):
    job = _make_job(status="pending")
    db.add(job)
    db.commit()
    db.refresh(job)
    resp = client.post(f"/api/v1/queue/{job.id}/retry")
    assert resp.status_code == 409


def test_retry_job_invalid_status_downloading(client, db):
    job = _make_job(status="downloading")
    db.add(job)
    db.commit()
    db.refresh(job)
    resp = client.post(f"/api/v1/queue/{job.id}/retry")
    assert resp.status_code == 409


def test_retry_job_failed(client, db):
    job = _make_job(status="failed", error_message="network error")
    db.add(job)
    db.commit()
    db.refresh(job)
    mock_task = MagicMock()
    mock_task.id = "new-celery-id"
    with patch("app.tasks.download.download_track.apply_async", return_value=mock_task):
        resp = client.post(f"/api/v1/queue/{job.id}/retry")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "pending"
    assert data["error_message"] is None
    assert data["progress_pct"] == 0.0


def test_retry_job_skipped(client, db):
    job = _make_job(status="skipped")
    db.add(job)
    db.commit()
    db.refresh(job)
    mock_task = MagicMock()
    mock_task.id = "new-celery-id"
    with patch("app.tasks.download.download_track.apply_async", return_value=mock_task):
        resp = client.post(f"/api/v1/queue/{job.id}/retry")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


def test_list_queue_marks_old_pending_job_failed_when_celery_task_failed(client, db):
    old = datetime.now(timezone.utc) - timedelta(minutes=20)
    job = _make_job(
        status="pending",
        celery_task_id="celery-task-xyz",
        created_at=old,
    )
    db.add(job)
    db.commit()

    with patch("app.tasks.celery_app.celery_app.AsyncResult") as mock_async_result:
        mock_async_result.return_value.state = "FAILURE"
        resp = client.get("/api/v1/queue")

    assert resp.status_code == 200
    db.refresh(job)
    assert job.status == "failed"
    assert "left pending" in (job.error_message or "")


def test_list_queue_keeps_recent_pending_job(client, db):
    recent = datetime.now(timezone.utc) - timedelta(minutes=1)
    job = _make_job(status="pending", celery_task_id="celery-task-recent", created_at=recent)
    db.add(job)
    db.commit()

    with patch("app.tasks.celery_app.celery_app.AsyncResult") as mock_async_result:
        mock_async_result.return_value.state = "FAILURE"
        resp = client.get("/api/v1/queue")

    assert resp.status_code == 200
    db.refresh(job)
    assert job.status == "pending"


def test_list_queue_marks_very_old_pending_job_failed_without_progress(client, db):
    very_old = datetime.now(timezone.utc) - timedelta(hours=3)
    job = _make_job(status="pending", celery_task_id="celery-task-old", created_at=very_old)
    db.add(job)
    db.commit()

    with patch("app.tasks.celery_app.celery_app.AsyncResult") as mock_async_result, \
         patch("app.api.queue._redis") as broker, \
         patch("app.tasks.celery_app.celery_app.control.inspect") as inspect:
        broker.get.return_value = None
        broker.exists.return_value = 0
        worker = inspect.return_value
        worker.active.return_value = worker.reserved.return_value = worker.scheduled.return_value = {"worker": []}
        mock_async_result.return_value.state = "PENDING"
        resp = client.get("/api/v1/queue")

    assert resp.status_code == 200
    db.refresh(job)
    assert job.status == "failed"
    assert "without progress" in (job.error_message or "")


@pytest.mark.parametrize("condition", ["backlog", "paused", "retry", "reserved", "scheduled", "active", "offline", "outage"])
def test_paced_queue_does_not_expire_waiting_jobs(client, db, condition, isolated_youtube_rate):
    job = _make_job(celery_task_id="waiting", created_at=datetime.now(timezone.utc) - timedelta(hours=12))
    db.add(job)
    db.commit()
    with patch("app.tasks.celery_app.celery_app") as celery, patch("app.api.queue._redis") as broker:
        broker.get.return_value = None
        broker.exists.return_value = int(condition == "backlog")
        isolated_youtube_rate.pttl.return_value = 9000 if condition == "paused" else -2
        if condition == "outage":
            broker.exists.side_effect = ConnectionError()
        worker = celery.control.inspect.return_value
        for name in ("active", "scheduled", "reserved"):
            entry = {"id": "waiting"}
            if name == "scheduled":
                entry = {"request": entry}
            getattr(worker, name).return_value = {"worker": [entry] if condition == name else []}
        if condition == "offline":
            worker.active.return_value = None
        celery.AsyncResult.return_value.state = "RETRY" if condition == "retry" else "PENDING"
        assert client.get("/api/v1/queue").status_code == 200
        if condition in ("backlog", "paused", "outage"):
            celery.control.inspect.assert_not_called()
            celery.AsyncResult.assert_not_called()
    db.refresh(job)
    assert job.status == "pending"


def test_active_download_visible_above_large_pending_queue(client, db):
    running = _make_job(status="downloading", youtube_id="running")
    db.add(running)
    db.add_all([_make_job(youtube_id=f"pending-{i}") for i in range(205)])
    db.commit()
    jobs = client.get("/api/v1/queue").json()
    assert len(jobs) == 200 and jobs[0]["youtube_id"] == "running"
