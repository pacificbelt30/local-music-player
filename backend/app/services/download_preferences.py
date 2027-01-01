"""Resolve saved media defaults without changing existing sources or syncs."""

from app.models import AppSetting
from app.tasks.scheduler import DEFAULTS


def apply_download_defaults(payload, db):
    from app.services.profiles import profile

    selected = (
        profile(db, payload.profile_id)
        if getattr(payload, "profile_id", None) is not None
        else None
    )
    for field in ("audio_format", "audio_quality"):
        if field not in payload.model_fields_set:
            key = "default_" + field
            row = db.get(AppSetting, key)
            setattr(
                payload, field, selected[field] if selected else row.value if row else DEFAULTS[key]
            )
    if payload.audio_format == "flac":
        payload.audio_quality = "best"
    return payload


def audio_options(db, audio_format, audio_quality):
    """Resolve the FLAC policy once, including for queued one-time downloads."""
    values = {
        "audio_format": audio_format,
        "audio_quality": "best" if audio_format == "flac" else audio_quality,
    }
    if audio_format == "flac":
        for name in ("flac_fallback", "flac_fallback_quality"):
            row = db.get(AppSetting, name)
            values[name] = row.value if row else DEFAULTS[name]
    return values


def processing_options(db):
    """Identical FFmpeg processing for library and playlist jobs."""
    keys = {
        "download_gain_percent": ("gain_percent", float),
        "silence_trim_start_secs": ("silence_trim_start_secs", float),
        "silence_trim_end_secs": ("silence_trim_end_secs", float),
        "ffmpeg_threads": ("ffmpeg_threads", int),
        "ffmpeg_memory_limit_mb": ("ffmpeg_memory_limit_mb", int),
        "celery_worker_concurrency": ("ffmpeg_concurrent_processes", int),
    }
    saved = dict(db.query(AppSetting.key, AppSetting.value).filter(AppSetting.key.in_(keys)).all())
    return {name: convert(saved.get(key, DEFAULTS[key])) for key, (name, convert) in keys.items()}
