"""YouTube backpressure without network traffic or wall-clock delays."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from app.config import settings
from app.models import (
    AppSetting,
    DownloadJob,
    PlaylistSyncTrack,
    Track,
    YoutubePlaylistSync,
)
from app.services import youtube_api_service as api
from app.services import youtube_rate as rate
from app.services import ytdlp_service
from app.services.task_lease import LeaseLost, check_lease, renewed
from app.tasks import download, scheduler, sync_playlist
from app.tasks.youtube_wait import defer
from celery.exceptions import Reject, Retry
from redis.exceptions import ConnectionError as RedisConnectionError

URL = "https://www.youtube.com/playlist?list=PLone"
GAP = "youtube_download_interval_seconds"
COOLDOWN = "youtube_cooldown_minutes"


def test_persisted_preferences_apply_to_next_request(client, db, isolated_youtube_rate):
    defaults = client.get("/api/v1/settings").json()
    assert (defaults[GAP], defaults[COOLDOWN]) == (10, 15)
    with rate.access(db, download=True):
        pass
    assert isolated_youtube_rate.eval.call_args.args[-1] == 10000
    assert client.patch("/api/v1/settings", json={GAP: 40, COOLDOWN: 25}).status_code == 200
    saved = client.get("/api/v1/settings").json()
    assert (saved[GAP], saved[COOLDOWN]) == (40, 25)
    with rate.access(db, download=True):
        pass
    assert isolated_youtube_rate.eval.call_args.args[-1] == 40000
    rate.record_refusal(db, 429, 3600)
    assert isolated_youtube_rate.eval.call_args.args[-3:] == (1500, 3600, 429)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (GAP, 0),
        (GAP, 301),
        (GAP, "1"),
        (COOLDOWN, 0),
        (COOLDOWN, 121),
        (COOLDOWN, True),
        (COOLDOWN, 1.5),
    ],
)
def test_invalid_pacing_cannot_disable_guard(client, field, value):
    assert client.patch("/api/v1/settings", json={field: value}).status_code == 422


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("ERROR: unable to download video data: HTTP Error 403: Forbidden", (403, 0)),
        ("HTTP/2 429 Too Many Requests", (429, 0)),
        ("429: Too Many Requests", (429, 0)),
        ("403 Forbidden", (403, 0)),
        ("HTTP Error 503: Service Unavailable", None),
        ("Failed to save track 403", None),
        ("private video", None),
    ],
)
def test_refusal_classification(message, expected):
    assert rate.refusal(RuntimeError(message)) == expected


def test_wrapped_http_errors_with_cycles_preserve_retry_after():
    cause = RuntimeError("upstream")
    cause.status = 403
    cause.response = SimpleNamespace(headers={"Retry-After": "5400"})
    middle = RuntimeError("extractor")
    middle.cause = cause
    problem = RuntimeError("could not read media")
    problem.exc_info = (type(middle), middle, None)
    cause.__context__ = problem
    assert rate.refusal(problem) == (403, 5400)
    del cause.status
    assert rate.refusal(problem) is None


def test_retry_after_dates_seconds_and_malformed_values():
    now = datetime.now(timezone.utc)
    assert rate.retry_after(" 120 ") == 120
    assert rate.retry_after("not a date") == rate.retry_after("-30") == 0
    assert rate.retry_after(format_datetime(now - timedelta(seconds=5))) == 0
    assert 3598 <= rate.retry_after(format_datetime(now + timedelta(hours=1), usegmt=True)) <= 3600


def response(status, data, headers=None):
    return httpx.Response(
        status,
        json=data,
        headers=headers,
        request=httpx.Request("GET", "https://example.invalid/test"),
    )


@pytest.mark.parametrize(
    ("code", "reason", "delay", "limited"),
    [
        (403, "insufficientPermissions", None, False),
        (403, "forbidden", None, False),
        (403, "userRateLimitExceeded", None, True),
        (403, "quotaExceeded", None, True),
        (403, "forbidden", "4500", True),
        (429, "rateLimitExceeded", "2400", True),
        (401, "unauthorized", None, False),
    ],
)
def test_data_api_limits_do_not_confuse_auth_or_scope_errors(
    code, reason, delay, limited, isolated_youtube_rate
):
    item = response(
        code, {"error": {"errors": [{"reason": reason}]}}, {"Retry-After": delay} if delay else {}
    )
    isolated_youtube_rate.eval.side_effect = [0, max(int(delay or 0), 900)]
    with patch.object(api.httpx, "get", return_value=item) as get:
        with pytest.raises(rate.YouTubeRefused if limited else httpx.HTTPStatusError) as error:
            api.get_my_playlists("token")
        get.assert_called_once()
    assert isolated_youtube_rate.eval.call_count == (2 if limited else 1)
    if limited:
        assert error.value.seconds == max(int(delay or 0), 900)
        assert error.value.scope is rate.Scope.DATA_API
        assert isolated_youtube_rate.eval.call_args.args[2:4] == (
            "lmp:youtube:api:pause",
            "lmp:youtube:api:strikes",
        )
        assert isolated_youtube_rate.eval.call_args.args[-3:] == (900, int(delay or 0), code)


def test_account_list_paces_each_page_and_fetches_duration_on_demand(client, isolated_youtube_rate):
    items = [
        response(
            200, {"items": [{"id": "PL1", "snippet": {"title": "A"}}], "nextPageToken": "more"}
        ),
        response(200, {"items": [{"id": "PL2", "snippet": {"title": "B"}}]}),
        response(
            200,
            {
                "items": [
                    {"snippet": {"resourceId": {"videoId": "abc"}, "title": "T", "position": 0}}
                ]
            },
        ),
        response(200, {"items": [{"contentDetails": {"duration": "PT2M1S"}}]}),
    ]
    with (
        patch.object(api, "get_fresh_access_token", return_value="token"),
        patch.object(api.httpx, "get", side_effect=items) as get,
    ):
        playlists = client.get("/api/v1/youtube/playlists?include_durations=false").json()
        assert [p["playlist_id"] for p in playlists] == ["PL1", "PL2"]
        assert all(p["total_duration_secs"] is None for p in playlists)
        assert get.call_count == isolated_youtube_rate.eval.call_count == 2
        total = client.get("/api/v1/youtube/playlists/PL1/duration")
        assert total.json() == {"total_duration_secs": 121}
        assert get.call_count == isolated_youtube_rate.eval.call_count == 4


def test_pause_returns_retry_after_without_contacting_youtube(client, isolated_youtube_rate):
    isolated_youtube_rate.eval.return_value = -69001
    with patch.object(ytdlp_service, "get_playlist_info") as read:
        result = client.post(
            "/api/v1/youtube/syncs", json={"source_type": "url", "source_url": URL}
        )
        assert result.status_code == 429 and result.headers["Retry-After"] == "70"
        read.assert_not_called()
    with (
        patch.object(api, "get_fresh_access_token", return_value="token"),
        patch.object(api.httpx, "get") as get,
    ):
        assert client.get("/api/v1/youtube/playlists/PL1/duration").status_code == 429
        get.assert_not_called()


def test_refusal_skips_account_fallback_and_remaining_intake_urls(client, isolated_youtube_rate):
    isolated_youtube_rate.eval.side_effect = [0, 900, -899988]
    with (
        patch.object(
            ytdlp_service,
            "get_playlist_info",
            side_effect=RuntimeError("HTTP Error 403: Forbidden"),
        ) as read,
        patch.object(api, "get_fresh_access_token") as token,
    ):
        result = client.post(
            "/api/v1/workspace/intake/preview", json={"text": URL + "\n" + URL + "2"}
        )
    assert result.status_code == 200
    assert [i["state"] for i in result.json()["items"]] == ["unavailable", "unavailable"]
    read.assert_called_once()
    token.assert_not_called()


def test_rate_status_reads_redis_and_reports_outages(client, isolated_youtube_rate):
    pipeline = isolated_youtube_rate.pipeline.return_value.__enter__.return_value
    read = pipeline.execute
    read.return_value = ("429", 64001)
    assert client.get("/api/v1/youtube/rate").json() == {
        "remaining_seconds": 65,
        "status_code": 429,
    }
    read.return_value = (None, -2)
    assert client.get("/api/v1/youtube/rate").json() == {
        "remaining_seconds": 0,
        "status_code": None,
    }
    read.side_effect = RedisConnectionError()
    assert client.get("/api/v1/youtube/rate").status_code == 503


def test_rate_status_can_read_both_clocks_in_one_transaction(client, isolated_youtube_rate):
    pipe = isolated_youtube_rate.pipeline.return_value.__enter__.return_value
    pipe.execute.return_value = ("403", 12501, "429", 62999)
    report = client.get("/api/v1/youtube/rate?include_api=true")
    assert report.json() == {
        "status_code": 403,
        "remaining_seconds": 13,
        "data_api": {"status_code": 429, "remaining_seconds": 63},
    }
    pipe.execute.assert_called_once()
    assert [c.args for c in pipe.get.call_args_list] == [
        ("lmp:youtube:pause",),
        ("lmp:youtube:api:pause",),
    ]


def test_media_pause_allows_account_browsing_search_and_privacy_changes(
    client, db, isolated_youtube_rate
):
    def start(script, count, pause, last, gap, interval):
        if pause == "lmp:youtube:pause":
            return -41000
        assert (pause, last, gap, interval) == (
            "lmp:youtube:api:pause",
            "lmp:youtube:api:metadata:last",
            "lmp:youtube:api:gap",
            1000,
        )
        return 0

    isolated_youtube_rate.eval.side_effect = start
    owned = {"items": [{"id": "PLtest", "snippet": {"title": "Example"}}]}
    with (
        patch.object(api, "get_fresh_access_token", return_value="token"),
        patch.object(api.httpx, "get", return_value=response(200, owned)) as get,
        patch.object(api.httpx, "put", return_value=response(200, {})) as put,
        patch.object(sync_playlist.sync_youtube_playlist, "apply_async") as send,
    ):
        listing = client.get("/api/v1/youtube/playlists?include_durations=false")
        assert listing.json()[0]["playlist_id"] == "PLtest"
        plan = client.post("/api/v1/workspace/intake/preview", json={"text": "Exa"}).json()
        assert plan["items"][0]["source_type"] == "api"
        result = client.post(
            "/api/v1/workspace/intake/commit", json={"token": plan["token"], "indices": [0]}
        )
        assert result.json()["complete"] is True
        assert send.call_args.kwargs["queue"] == "playlist-api"
        changed = client.patch(
            "/api/v1/youtube/playlists/PLtest/privacy", json={"privacy_status": "private"}
        )
        assert changed.status_code == 200
        assert get.call_count == 3 and put.call_count == 1
        assert all(
            c.args[0] == "lmp:youtube:api:metadata"
            for c in isolated_youtube_rate.lock.call_args_list
        )
        with (
            pytest.raises(rate.WaitForYouTube, match="yt-dlp") as wait,
            rate.access(db, download=True),
        ):
            pytest.fail("paused download was admitted")
        assert wait.value.seconds == 41


def test_api_quota_does_not_stop_yt_dlp_and_blocked_api_does_not_retry(
    client, db, isolated_youtube_rate
):
    isolated_youtube_rate.eval.side_effect = [0, 4200, 0, 0, -4199000]
    quota = response(
        403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}, {"Retry-After": "4200"}
    )
    with (
        patch.object(api, "get_fresh_access_token", return_value="token"),
        patch.object(api.httpx, "get", return_value=quota) as get,
    ):
        failed = client.get("/api/v1/youtube/playlists?include_durations=false")
        assert failed.status_code == 429 and failed.headers["Retry-After"] == "4200"
        assert "YouTube Data API" in failed.json()["detail"]
        for download_media in (False, True):
            with rate.access(db, download=download_media):
                assert isolated_youtube_rate.eval.call_args.args[2] == "lmp:youtube:pause"
        refused = client.get("/api/v1/youtube/playlists/PL1/duration")
        assert refused.status_code == 429 and refused.headers["Retry-After"] == "4199"
        assert "YouTube Data API" in refused.json()["detail"]
        get.assert_called_once()


def test_busy_api_lock_does_not_inherit_media_pause(db, isolated_youtube_rate):
    isolated_youtube_rate.lock.return_value.acquire.return_value = False
    isolated_youtube_rate.pttl.side_effect = lambda key: 41000 if key == "lmp:youtube:pause" else -2
    with (
        pytest.raises(rate.WaitForYouTube) as exc,
        rate.access(db, scope=rate.Scope.DATA_API, wait_seconds=0),
    ):
        pytest.fail("busy request was admitted")
    assert not exc.value.paused and exc.value.scope is rate.Scope.DATA_API
    assert rate.paused() and not rate.paused(rate.Scope.DATA_API)


@pytest.mark.parametrize("scope", list(rate.Scope))
def test_refusal_preserves_scope_after_celery_json_roundtrip(scope):
    from app.tasks.celery_app import celery_app

    backend = celery_app.backend
    error = rate.YouTubeRefused(403, 900, scope)
    data = backend.decode(backend.encode(backend.prepare_exception(error)))
    restored = backend.exception_to_python(data)
    assert restored.scope is scope
    assert str(restored) == str(error)


@pytest.mark.parametrize("lane", [False, True])
def test_held_slot_or_long_gap_defers_without_consuming_attempts(db, isolated_youtube_rate, lane):
    lock = isolated_youtube_rate.lock.return_value
    lock.acquire.return_value = False
    with pytest.raises(rate.WaitForYouTube) as busy, rate.access(db, download=lane, wait_seconds=0):
        pytest.fail("admitted while occupied")
    assert not busy.value.paused
    lock.release.assert_not_called()
    isolated_youtube_rate.pttl.return_value = 30001
    with (
        pytest.raises(rate.WaitForYouTube) as paused,
        rate.access(db, download=lane, wait_seconds=0),
    ):
        pytest.fail("admitted during cooldown")
    assert paused.value.paused and paused.value.seconds == 31
    lock.acquire.return_value = True
    isolated_youtube_rate.eval.return_value = 117000
    with (
        pytest.raises(rate.WaitForYouTube) as delayed,
        rate.access(db, download=lane, wait_seconds=0),
    ):
        pytest.fail("admitted during gap")
    assert not delayed.value.paused and delayed.value.seconds == 117
    lock.release.assert_called_once()


def test_losing_outer_lease_is_detected_inside_shared_gate(db):
    lease = MagicMock()
    with renewed(lease, 60):
        with pytest.raises(LeaseLost):
            with rate.access(db):
                lease.owned.return_value = False
        with pytest.raises(LeaseLost):
            check_lease()
    check_lease()
    lease.release.assert_called_once()


@pytest.mark.parametrize(("seconds", "countdown"), [(17, 17), (10000, 900)])
def test_defer_uses_original_task_signature_and_retry_budget(seconds, countdown):
    task = MagicMock()
    task.request = SimpleNamespace(called_directly=False, is_eager=False, retries=3)
    with pytest.raises(Retry) as result:
        defer(task, rate.WaitForYouTube(seconds))
    task.signature_from_request.assert_called_once_with(countdown=countdown, retries=3)
    task.signature_from_request.return_value.apply_async.assert_called_once_with(priority=0)
    assert result.value.when == countdown
    task.retry.assert_not_called()


def test_defer_rejects_failed_republish():
    task = MagicMock()
    task.request = SimpleNamespace(called_directly=False, is_eager=False, retries=0)
    task.signature_from_request.return_value.apply_async.side_effect = ConnectionError()
    with pytest.raises(Reject) as result:
        defer(task, rate.WaitForYouTube(3200))
    assert result.value.requeue


@pytest.mark.parametrize(
    ("periodic", "last_run"),
    [
        (scheduler.periodic_playlist_refresh, "url_sync_last_run"),
        (scheduler.periodic_youtube_playlist_sync, "youtube_api_sync_last_run"),
        (scheduler.periodic_youtube_playlist_sync, "youtube_url_sync_last_run"),
    ],
)
def test_throttled_scheduled_sync_does_not_accumulate_requests(
    db, isolated_youtube_rate, periodic, last_run
):
    isolated_youtube_rate.pttl.return_value = 15000
    with (
        patch.object(scheduler, "SessionLocal", return_value=db),
        patch.object(download.resolve_url, "apply_async") as send,
        patch.object(sync_playlist.sync_youtube_playlist, "apply_async") as run,
    ):
        periodic.run()
    assert db.get(AppSetting, last_run) is None
    send.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("waiting", ["api", "url"])
def test_scheduled_sync_runs_only_the_available_method_then_catches_up(
    db, isolated_youtube_rate, waiting
):
    for method in ("api", "url"):
        db.add(YoutubePlaylistSync(playlist_id=method, playlist_name=method, source_type=method))
        db.add(
            YoutubePlaylistSync(
                playlist_id=method + "-off",
                playlist_name="Paused",
                source_type=method,
                enabled=False,
            )
        )
    db.commit()
    ids = {s.source_type: s.id for s in db.query(YoutubePlaylistSync).filter_by(enabled=True)}
    ready = "url" if waiting == "api" else "api"
    clocks = {"api": "youtube_api_sync_last_run", "url": "youtube_url_sync_last_run"}
    key = "lmp:youtube:api:pause" if waiting == "api" else "lmp:youtube:pause"
    isolated_youtube_rate.pttl.side_effect = lambda k: 15000 if k == key else -2
    with (
        patch.object(scheduler, "SessionLocal", return_value=db),
        patch.object(sync_playlist.sync_youtube_playlist, "apply_async") as send,
    ):
        scheduler.periodic_youtube_playlist_sync.run()
        assert db.get(AppSetting, clocks[waiting]) is None
        assert db.get(AppSetting, clocks[ready]) is not None
        isolated_youtube_rate.pttl.side_effect = None
        scheduler.periodic_youtube_playlist_sync.run()
        scheduler.periodic_youtube_playlist_sync.run()
        assert [c.kwargs["args"] for c in send.call_args_list] == [[ids[ready]], [ids[waiting]]]
        for c, kind in zip(send.call_args_list, (ready, waiting)):
            assert c.kwargs.get("queue", "downloads") == (
                "playlist-api" if kind == "api" else "downloads"
            )


def test_beat_checks_api_even_when_download_worker_is_full(db):
    from app.tasks.celery_app import celery_app

    checks = [
        entry
        for entry in celery_app.conf.beat_schedule.values()
        if entry["task"] == scheduler.periodic_youtube_playlist_sync.name
    ]
    assert len(checks) == 2
    for entry in checks:
        source = entry["kwargs"]["source_type"]
        queue = celery_app.amqp.router.route(entry.get("options", {}).copy(), entry["task"])[
            "queue"
        ].name
        assert queue == ("playlist-api" if source == "api" else "scheduler")
        with (
            patch.object(scheduler, "SessionLocal", return_value=db),
            patch.object(sync_playlist, "enqueue_sync") as enqueue,
        ):
            sync = YoutubePlaylistSync(playlist_id=source, playlist_name=source, source_type=source)
            db.add(sync)
            db.commit()
            sync_id = sync.id
            scheduler.periodic_youtube_playlist_sync.run(**entry["kwargs"])
            enqueue.assert_called_once_with(sync_id, source)


def create_waiting_track(db):
    sync = YoutubePlaylistSync(playlist_id="PL1", playlist_name="Example")
    db.add(sync)
    db.flush()
    track = PlaylistSyncTrack(
        playlist_sync_id=sync.id, youtube_id="track", title="Song", celery_task_id="attempt"
    )
    db.add(track)
    db.commit()
    return sync, track


def test_pausing_playlist_during_wait_prevents_download(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "downloads_path", tmp_path)
    sync, track = create_waiting_track(db)

    @contextmanager
    def pause(*args, **kwargs):
        sync.enabled = False
        db.commit()
        yield

    with (
        patch.object(rate, "access", pause),
        patch.object(ytdlp_service, "download_track") as fetch,
    ):
        sync_playlist.download_playlist_sync_track.run(track.id)
        fetch.assert_not_called()
    db.refresh(track)
    assert track.status == "pending" and track.celery_task_id is None


@pytest.mark.parametrize("playlist", [False, True])
def test_refused_replacement_preserves_file_options_and_attempt(
    db, tmp_path, monkeypatch, isolated_youtube_rate, playlist
):
    monkeypatch.setattr(settings, "downloads_path", tmp_path)
    existing = tmp_path / "existing.mp3"
    existing.write_bytes(b"saved music")
    options = {"audio_format": "mp3", "audio_quality": "320"}
    if playlist:
        _, record = create_waiting_track(db)
        record.file_path = str(existing)
        record.audio_request = {"options": options}
        task = sync_playlist.download_playlist_sync_track
    else:
        track = Track(youtube_id="song", title="Song", file_path=str(existing), file_format="mp3")
        db.add(track)
        db.flush()
        record = DownloadJob(
            youtube_id=track.youtube_id,
            celery_task_id="attempt",
            audio_request={"track_id": track.id, "options": options},
        )
        db.add(record)
        task = download.download_track
    db.commit()
    isolated_youtube_rate.eval.side_effect = [0, 1800]
    with (
        patch.object(download, "SessionLocal", sync_playlist.SessionLocal),
        patch.object(
            ytdlp_service, "download_track", side_effect=RuntimeError("HTTP 403 Forbidden")
        ) as fetch,
        patch.object(task, "retry", side_effect=Retry()) as retry,
    ):
        with pytest.raises(Retry):
            task.run(record.id)
        fetch.assert_called_once()
        assert retry.call_args.kwargs["countdown"] == 900
    db.refresh(record)
    assert record.status == "pending" and record.celery_task_id == "attempt"
    assert record.started_at is None and record.error_message is None
    assert record.audio_request["options"] == options
    assert existing.read_bytes() == b"saved music"


def test_paused_manual_sync_is_deferred_when_a_previous_automatic_sync_still_owns_the_lock(db):
    sync, _ = create_waiting_track(db)
    sync.enabled = False
    db.commit()
    lock = MagicMock()
    lock.acquire.return_value = False
    with (
        patch.object(sync_playlist._redis, "lock", side_effect=lambda *args, **kwargs: lock),
        patch.object(sync_playlist, "defer") as retry,
        patch.object(ytdlp_service, "get_playlist_info") as read,
    ):
        sync_playlist.sync_youtube_playlist.run(sync.id)
        retry.assert_not_called()
        sync_playlist.sync_youtube_playlist.run(sync.id, manual=True)
        retry.assert_called_once()
        assert retry.call_args.args[1].seconds == 3
        read.assert_not_called()
    lock.release.assert_not_called()


@pytest.mark.parametrize("operation", ["resolve_url", "get_playlist_info", "download_track"])
def test_yt_dlp_does_not_retry_inside_the_worker(tmp_path, operation):
    with patch.object(ytdlp_service.yt_dlp, "YoutubeDL") as ydl:
        ydl.return_value.__enter__.return_value.extract_info.side_effect = RuntimeError("stopped")
        with pytest.raises(RuntimeError, match="stopped"):
            if operation == "download_track":
                ytdlp_service.download_track("example", "mp3", "320", 0, base_path=tmp_path)
            else:
                getattr(ytdlp_service, operation)(URL)
    options = ydl.call_args.args[0]
    assert options["retries"] == options["fragment_retries"] == options["extractor_retries"] == 0
    assert options["sleep_interval_requests"] >= 1
    assert options["concurrent_fragment_downloads"] == 1
    assert options["skip_unavailable_fragments"] is False


@pytest.mark.parametrize(
    "task", [download.download_track, sync_playlist.download_playlist_sync_track]
)
def test_deferred_media_precedes_untouched_tracks_and_recovery_sees_both_queues(task):
    from app.api.queue import _DOWNLOAD_QUEUES
    from app.tasks.celery_app import celery_app

    router = celery_app.amqp.router
    bulk = router.route({}, task.name)
    retry = router.route({"priority": 0}, task.name)
    assert bulk["queue"].name == retry["queue"].name == "downloads"
    assert bulk["priority"] == 3 and retry["priority"] == 0
    assert task.acks_late
    assert "downloads" in _DOWNLOAD_QUEUES and any(q.endswith("3") for q in _DOWNLOAD_QUEUES)
    assert celery_app.conf.worker_eta_task_limit == 4


@pytest.mark.parametrize(
    "task,queue",
    [
        (sync_playlist.download_playlist_sync_track, "downloads"),
        (sync_playlist.sync_youtube_playlist, "playlist-api"),
    ],
)
def test_real_celery_signature_preserves_manual_arguments_attempt_and_retry_budget(task, queue):
    task.push_request(
        id="same-attempt",
        called_directly=False,
        args=(42,),
        kwargs={"manual": True},
        retries=2,
        delivery_info={"exchange": "", "routing_key": queue, "priority": 3},
    )
    try:
        with patch.object(task, "apply_async") as send, pytest.raises(Retry):
            defer(task, rate.WaitForYouTube(1200))
    finally:
        task.pop_request()
    options = send.call_args.kwargs
    assert send.call_args.args[:2] == ((42,), {"manual": True})
    assert options["priority"] == 0 and options["queue"] == queue
    assert options["task_id"] == "same-attempt" and options["retries"] == 2
    assert options["countdown"] == 900
