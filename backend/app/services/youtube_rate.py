"""Coordinate each YouTube client's limits across web and worker processes."""

import math
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum

import httpx
import redis

from app.config import settings
from app.models import AppSetting
from app.services.task_lease import check_lease, renewed

_client = redis.Redis.from_url(
    settings.redis_url, decode_responses=True, socket_timeout=3, socket_connect_timeout=3
)


class Scope(Enum):
    # Retain in-flight yt-dlp leases, pauses and retry counts across upgrades.
    YTDLP = "lmp:youtube:"
    DATA_API = "lmp:youtube:api:"

    @property
    def label(self):
        return "YouTube Data API" if self is Scope.DATA_API else "yt-dlp"


# Increase the cooldown for repeated refusals. A later response can extend a
# pause but can never shorten a Retry-After that is already in effect.
_BLOCK = """
local strikes = redis.call('incr', KEYS[2])
local delay = math.min(7200, tonumber(ARGV[1]) * 2 ^ math.min(strikes - 1, 7))
delay = math.max(delay, tonumber(ARGV[2]))
if redis.call('pttl', KEYS[1]) < delay * 1000 then
    redis.call('set', KEYS[1], ARGV[3], 'EX', delay)
end
local remaining = math.ceil(redis.call('pttl', KEYS[1]) / 1000)
redis.call('expire', KEYS[2], remaining + 3600)
return remaining
"""
# The lock and interval key have separate lifetimes. Finishing a fast request
# releases the lock, not the interval. Redis time is shared by all containers.
_START = """
local pause = redis.call('pttl', KEYS[1])
if pause > 0 then return -pause end
-- Keep the last start for the maximum configurable interval. This lets a
-- change to the setting take effect without resetting another worker's timer.
local remaining = redis.call('pttl', KEYS[2])
local lane_gap = tonumber(ARGV[1]) - (300000 - remaining)
local gap = math.max(lane_gap, redis.call('pttl', KEYS[3]))
if gap > 0 then return gap end
redis.call('psetex', KEYS[2], 300000, '1')
redis.call('psetex', KEYS[3], 1000, '1')
return 0
"""


class WaitForYouTube(RuntimeError):
    """Admission was deferred. No upstream request was made."""

    def __init__(self, seconds, *, paused=True, scope=Scope.YTDLP):
        self.seconds = max(1, math.ceil(seconds))
        self.paused = paused
        self.scope = scope
        reason = "一時停止中です" if paused else "混み合っています"
        super().__init__(
            f"{scope.label}での取得は{reason}。約{self.seconds}秒後にもう一度お試しください。"
        )


class YouTubeRefused(RuntimeError):
    """A real failed request, distinct from a job that is waiting for its turn."""

    def __init__(self, code, seconds, scope=Scope.YTDLP):
        self.code = code
        self.seconds = seconds
        # Celery recreates exceptions from their JSON-encoded arguments.
        self.scope = Scope[scope] if isinstance(scope, str) else scope
        super().__init__(code, seconds, self.scope.name)

    def __str__(self):
        return f"{self.scope.label}での取得を一時停止します（HTTP {self.code}）。"


def _setting(db, name):
    if db is None:
        from app.database import SessionLocal

        with SessionLocal() as session:
            return _setting(session, name)
    from app.tasks.scheduler import DEFAULTS

    value = db.query(AppSetting.value).filter_by(key=name).scalar()
    return int(value if value is not None else DEFAULTS[name])


def retry_after(value):
    if value is None:
        return 0
    try:
        if str(value).strip().isdigit():
            # Keep the Redis EX argument in a safe numeric range.
            return min(int(value), 315360000)
        date = parsedate_to_datetime(str(value))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, math.ceil((date - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return 0


def http_error(exc):
    from fastapi import HTTPException

    return HTTPException(429, detail=str(exc), headers={"Retry-After": str(exc.seconds)})


def _upstream_refusal(exc):
    """yt-dlp wraps its HTTPError in DownloadError.exc_info and ExtractorError.cause."""
    pending = [exc]
    seen = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        response = getattr(current, "response", None)
        code = getattr(current, "status", None) or getattr(current, "code", None)
        if code in (403, 429):
            headers = getattr(response, "headers", None) or getattr(current, "headers", None) or {}
            return code, retry_after(headers.get("Retry-After") or headers.get("retry-after"))
        pending.extend((current.__cause__, current.__context__, getattr(current, "cause", None)))
        info = getattr(current, "exc_info", None)
        if isinstance(info, tuple) and len(info) > 1:
            pending.append(info[1])
    return None


def refusal(exc):
    """Only upstream HTTP refusals qualify. OAuth scope and local errors do not."""
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        code = response.status_code
        if code == 403:
            try:
                errors = response.json()["error"]["errors"]
                limited = any(
                    e["reason"]
                    in {
                        "rateLimitExceeded",
                        "userRateLimitExceeded",
                        "quotaExceeded",
                        "dailyLimitExceeded",
                    }
                    for e in errors
                )
            except (ValueError, TypeError, KeyError):
                limited = False
            if not limited and "retry-after" not in response.headers:
                return None
        if code in (403, 429):
            return code, retry_after(response.headers.get("retry-after"))
        return None
    code = getattr(exc, "youtube_status", None)
    if code in (403, 429):
        return code, getattr(exc, "youtube_retry_after", 0)
    upstream = _upstream_refusal(exc)
    if upstream:
        return upstream
    match = re.search(
        r"\b(?:HTTP(?:\s+Error|/[\d.]+)?[ :]+(403|429)\b|(403)[: ]+\s*Forbidden\b|(429)[: ]+\s*Too Many Requests\b)",
        str(exc),
        re.IGNORECASE,
    )
    if match:
        return int(next(v for v in match.groups() if v)), 0
    return None


def record_refusal(db, code, seconds=0, *, scope=Scope.YTDLP):
    base = _setting(db, "youtube_cooldown_minutes") * 60
    prefix = scope.value
    delay = _client.eval(_BLOCK, 2, prefix + "pause", prefix + "strikes", base, seconds, code)
    return YouTubeRefused(code, delay, scope)


def _status(code, ms):
    return {
        "status_code": int(code) if code and ms > 0 else None,
        "remaining_seconds": max(0, math.ceil(ms / 1000)),
    }


def status(*, include_api=False):
    """Keep the existing yt-dlp response and optionally include API status in the same read."""
    with _client.pipeline() as pipe:
        key = Scope.YTDLP.value + "pause"
        pipe.get(key).pttl(key)
        if include_api:
            key = Scope.DATA_API.value + "pause"
            pipe.get(key).pttl(key)
        result = pipe.execute()
    state = _status(*result[:2])
    if include_api:
        state["data_api"] = _status(*result[2:])
    return state


def paused(scope=Scope.YTDLP):
    return _client.pttl(scope.value + "pause") > 0


@contextmanager
def access(db=None, *, download=False, wait_seconds=5, scope=Scope.YTDLP):
    """Isolate the Data API from the yt-dlp metadata and download lanes."""
    if download and scope is not Scope.YTDLP:
        raise ValueError("Only yt-dlp downloads media")
    prefix = scope.value
    pause = prefix + "pause"
    lane = "download" if download else "metadata"
    ttl = settings.sync_lock_timeout_seconds
    deadline = time.monotonic() + wait_seconds
    lock = _client.lock(prefix + lane, timeout=ttl, thread_local=False)
    while True:
        delay = 1.0
        if lock.acquire(blocking=False):
            with renewed(lock, ttl):
                gap_ms = (
                    1000 * _setting(db, "youtube_download_interval_seconds") if download else 1000
                )
                ms = _client.eval(_START, 3, pause, prefix + lane + ":last", prefix + "gap", gap_ms)
                if ms < 0:
                    raise WaitForYouTube(-ms / 1000, scope=scope)
                if not ms:
                    try:
                        yield
                        check_lease()
                    except (WaitForYouTube, YouTubeRefused):
                        raise
                    except Exception as exc:
                        limited = refusal(exc)
                        if limited:
                            raise record_refusal(db, *limited, scope=scope) from exc
                        raise
                    return
                delay = ms / 1000
        else:
            pause_ms = _client.pttl(pause)
            if pause_ms > 0:
                raise WaitForYouTube(pause_ms / 1000, scope=scope)
        if time.monotonic() + delay > deadline:
            raise WaitForYouTube(delay if delay >= 1 else 3, paused=False, scope=scope)
        time.sleep(delay)
