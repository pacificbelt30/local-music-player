from celery import Celery
from celery.schedules import crontab

from app.config import settings

PLAYLIST_API_QUEUE = "playlist-api"

celery_app = Celery(
    "music_player",
    broker=settings.redis_url,
    backend=settings.redis_result_backend,
    include=["app.tasks.download", "app.tasks.scheduler", "app.tasks.sync_playlist", "app.tasks.maintenance", "app.tasks.ytdlp_update"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    # Keep large batches in Redis instead of reserving them all in RAM while
    # downloads are paced. Celery 5.6+ also limits delayed messages in memory.
    worker_prefetch_multiplier=1,
    worker_eta_task_limit=4,
    # Redis consumes priority zero before three. Keep deferred attempts and
    # short metadata requests ahead of the untouched tracks in a large batch.
    task_routes={
        "app.tasks.download.download_track": {"queue": "downloads", "priority": 3},
        "app.tasks.sync_playlist.download_playlist_sync_track": {"queue": "downloads", "priority": 3},
        "app.tasks.download.*": {"queue": "downloads"},
        "app.tasks.scheduler.*": {"queue": "scheduler"},
        "app.tasks.sync_playlist.*": {"queue": "downloads"},
        "app.tasks.maintenance.*": {"queue": "scheduler"},
        "app.tasks.ytdlp_update.*": {"queue": "updates"},
    },
    beat_schedule={
        "purge-retained-removals": {"task":"app.tasks.maintenance.purge_removed_tracks", "schedule":crontab(minute=0,hour=3)},
        "check-ytdlp-update": {
            "task": "app.tasks.ytdlp_update.check",
            "schedule": crontab(minute="*/5"),
            "options": {"expires": 300},
        },
        "check-playlist-refresh": {
            "task": "app.tasks.scheduler.periodic_playlist_refresh",
            "schedule": crontab(minute="*/5"),
        },
        "check-youtube-playlist-sync": {
            "task": "app.tasks.scheduler.periodic_youtube_playlist_sync",
            "kwargs": {"source_type": "api"},
            "options": {"queue": PLAYLIST_API_QUEUE},
            "schedule": crontab(minute="*/5"),
        },
        "check-youtube-url-playlist-sync": {
            "task": "app.tasks.scheduler.periodic_youtube_playlist_sync",
            "kwargs": {"source_type": "url"},
            "schedule": crontab(minute="*/5"),
        },
        "check-oauth-expiry": {
            "task": "app.tasks.scheduler.periodic_oauth_expiry_check",
            "schedule": crontab(minute="*/5"),
        },
    },
)

# Apply worker concurrency from DB if configured (takes effect on worker startup)
try:
    from app.database import SessionLocal as _SessionLocal
    from app.models import AppSetting as _AppSetting
    _db = _SessionLocal()
    _row = _db.get(_AppSetting, "celery_worker_concurrency")
    _concurrency = int(_row.value) if _row and _row.value else 0
    _db.close()
    if _concurrency > 0:
        celery_app.conf.worker_concurrency = _concurrency
except Exception:
    pass
