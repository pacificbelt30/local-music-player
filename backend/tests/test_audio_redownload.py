"""A replacement must be deliberate, recoverable, and safe for existing files."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from app.config import settings
from app.models import (
    DownloadJob,
    PlaylistSyncTrack,
    PlaylistTrack,
    Track,
    UrlSource,
    YoutubePlaylistSync,
)
from app.services.audio_files import publish_audio
from app.tasks.download import download_track
from app.tasks.sync_playlist import download_playlist_sync_track

ROOT = "/api/v1/workspace/redownload"
TARGET = {"audio_format": "mp3", "audio_quality": "320"}


@pytest.fixture
def saved(db, tmp_path, monkeypatch):
    from app.database import SessionLocal

    monkeypatch.setattr("app.tasks.download.SessionLocal", SessionLocal)
    monkeypatch.setattr(settings, "downloads_path", tmp_path)
    monkeypatch.setattr("app.tasks.download.notify", MagicMock())
    monkeypatch.setattr("app.tasks.sync_playlist.notify", MagicMock())
    monkeypatch.setattr("app.tasks.download._redis.delete", MagicMock())
    monkeypatch.setattr("app.tasks.sync_playlist._redis.delete", MagicMock())
    sync = YoutubePlaylistSync(
        playlist_id="PL", playlist_name="List", enabled=False, dir_name="List"
    )
    source = UrlSource(url="https://youtu.be/fixture", canonical_url="example", url_type="video")
    db.add_all([sync, source])
    db.flush()
    lib = tmp_path / "manual" / "custom.mp3"
    song = tmp_path / "List" / "first.mp3"
    for p in (lib, song):
        p.parent.mkdir()
        p.write_bytes(b"original")
    track = Track(
        youtube_id="fixture",
        title="Edited title",
        artist="Edited artist",
        album="Edited album",
        file_path=str(lib),
        file_format="mp3",
        file_size_bytes=8,
        play_count=13,
    )
    job = DownloadJob(youtube_id=track.youtube_id, url_source_id=source.id, status="complete")
    item = PlaylistSyncTrack(
        playlist_sync_id=sync.id,
        youtube_id="first",
        title="First",
        file_format="mp3",
        file_path=str(song),
        file_size_bytes=8,
        status="complete",
        file_quality="192",
    )
    db.add_all([track, job, item])
    db.flush()
    db.add(PlaylistTrack(url_source_id=source.id, track_id=track.id, position=3))
    db.commit()
    return track, job, item, sync, source


@pytest.fixture
def dispatched(monkeypatch):
    lib, sync = MagicMock(), MagicMock()
    monkeypatch.setattr(download_track, "apply_async", lib)
    monkeypatch.setattr(download_playlist_sync_track, "apply_async", sync)
    return lib, sync


def preview(client, **options):
    r = client.post(ROOT + "/preview", json={**TARGET, **options})
    assert r.status_code == 200, r.text
    return r.json()


def commit(client, plan, expected=200):
    r = client.post(ROOT + "/apply", json={"token": plan["token"]})
    assert r.status_code == expected, r.text
    return r.json()


def output(**kw):
    fmt = kw["audio_format"]
    path = kw["base_path"] / f"New title.{fmt}"
    path.write_bytes(b"new media")
    return {
        "title": "New title",
        "artist": "New artist",
        "album": "New album",
        "file_format": fmt,
        "file_quality": kw["audio_quality"],
        "file_bitrate_kbps": 320 if fmt == "mp3" else None,
        "file_path": str(path),
        "file_size_bytes": 9,
    }


def test_preview_is_read_only_filters_and_protects_against_double_submit(
    client, db, saved, dispatched
):
    track, job, item, sync, source = saved
    for kind, fields in [
        ("video", {"file_format": "mp4"}),
        ("excluded", {"excluded": True}),
        ("deleted", {"status": "removed"}),
        ("skip", {"status": "skipped"}),
        ("active", {"status": "downloading"}),
        ("queue", {"status": "pending"}),
        ("empty", {"file_path": None}),
        ("same", {"file_quality": "320"}),
    ]:
        row = PlaylistSyncTrack(
            playlist_sync_id=sync.id,
            youtube_id=kind,
            title=kind,
            file_format="mp3",
            file_quality="192",
            file_path=f"{kind}.mp3",
            status="complete",
        )
        for key, value in fields.items():
            setattr(row, key, value)
        db.add(row)
    db.commit()
    p = preview(client, library=True, sync_ids=[sync.id, sync.id])
    assert p["redownload_count"] == 2 and p["library_count"] == 1
    assert p["existing_bytes"] == 16 and p["excluded_count"] == 7
    assert p["unknown_quality_count"] == 1 and p["same_count"] == 1
    assert all(not task.called for task in dispatched)
    assert job.status == item.status == "complete"
    other = preview(client, library=True, sync_ids=[sync.id])
    first = commit(client, p)
    assert first == commit(client, p) and first["queued"] == 2
    commit(client, other, 409)
    assert all(task.call_count == 1 for task in dispatched)
    db.expire_all()
    assert job.status == item.status == "pending"
    assert sync.enabled is False and sync.audio_quality == source.audio_quality == "192"
    assert item.audio_request["options"] == job.audio_request["options"] == TARGET
    assert dispatched[1].call_args.kwargs["kwargs"]["manual"] is True
    assert dispatched[0].call_args.kwargs["task_id"] == job.celery_task_id
    assert dispatched[1].call_args.kwargs["task_id"] == item.celery_task_id
    assert Path(track.file_path).read_bytes() == b"original"
    assert client.get(f"/api/v1/youtube/syncs/{sync.id}/tracks").json()[0]["stream_url"]


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"library": True, "track_ids": [1]},
        {"track_ids": [-1]},
        {"sync_track_ids": [0]},
        {"sync_ids": [1], "sync_track_ids": [2]},
        {"library": True, "audio_format": "mp4"},
        {"library": True, "audio_quality": "383"},
        {"library": True, "unknown": True},
    ],
)
def test_invalid_preview_rejected(client, fields):
    assert client.post(ROOT + "/preview", json={**TARGET, **fields}).status_code == 422


def test_no_implicit_redownload_of_same_files_and_force_is_explicit(client, db, saved, dispatched):
    track, job, item, sync, source = saved
    track.file_quality = "320"
    db.commit()
    plan = preview(client, track_ids=[track.id])
    assert plan["same_count"] == 1 and not plan["token"]
    plan = preview(client, track_ids=[track.id], force=True)
    assert commit(client, plan)["queued"] == 1
    dispatched[1].assert_not_called()


@pytest.mark.parametrize("change", ["delete", "busy", "quality", "fallback"])
def test_confirm_rechecks_selection_and_fallback_settings(client, db, saved, dispatched, change):
    track, job, item, sync, source = saved
    plan = preview(client, library=True, sync_track_ids=[item.id], audio_format="flac")
    if change == "delete":
        db.delete(item)
    if change == "busy":
        job.status = "downloading"
    if change == "quality":
        track.file_quality = "256"
    if change == "fallback":
        client.patch("/api/v1/settings", json={"flac_fallback": "m4a"})
    db.commit()
    commit(client, plan, 409)
    assert all(not task.called for task in dispatched)


def test_orphan_file_keeps_identity_metadata_and_retries_without_registration(
    client, db, saved, dispatched
):
    track, job, _, _, source = saved
    db.delete(source)
    db.commit()
    assert db.query(DownloadJob).count() == 0
    p = preview(client, track_ids=[track.id])
    commit(client, p)
    record = db.query(DownloadJob).one()
    assert record.url_source_id is None
    with patch("app.services.ytdlp_service.download_track", side_effect=output) as encoder:
        download_track.run(record.id)
    db.expire_all()
    assert encoder.call_args.kwargs["audio_quality"] == "320"
    assert record.status == "complete" and not record.audio_request
    assert (track.title, track.artist, track.album, track.play_count) == (
        "Edited title",
        "Edited artist",
        "Edited album",
        13,
    )
    assert Path(track.file_path).read_bytes() == b"new media"
    assert track.file_quality == "320" and track.file_bitrate_kbps == 320
    assert client.get("/api/v1/tracks").json()[0]["file_quality"] == "320"
    assert client.get(f"/api/v1/stream/{track.id}").headers["cache-control"] == "private, no-cache"


def test_redownload_mixed_targets_preserves_old_formats_and_links(client, db, saved, dispatched):
    track, job, item, sync, source = saved
    originals = [Path(track.file_path), Path(item.file_path)]
    client.patch("/api/v1/settings", json={"flac_fallback": "mp3", "flac_fallback_quality": "256"})
    plan = preview(client, library=True, sync_ids=[sync.id], audio_format="flac")
    assert plan["options"]["audio_quality"] == "best"
    commit(client, plan)
    client.patch("/api/v1/settings", json={"flac_fallback": "none"})
    with patch("app.services.ytdlp_service.download_track", side_effect=output) as encoder:
        download_track.run(job.id)
        download_playlist_sync_track.run(item.id, manual=True)
    db.expire_all()
    for call in encoder.call_args_list:
        assert (
            call.kwargs["flac_fallback"] == "mp3" and call.kwargs["flac_fallback_quality"] == "256"
        )
        assert call.kwargs["audio_format"] == "flac"
    assert track.file_format == item.file_format == "flac"
    assert track.file_quality == item.file_quality == "best"
    assert item.status == job.status == "complete" and not item.audio_request
    assert sync.enabled is False and source.audio_format == sync.audio_format == "mp3"
    assert db.query(PlaylistTrack).one().position == 3
    assert all(path.read_bytes() == b"original" for path in originals)
    assert Path(item.file_path).read_bytes() == Path(track.file_path).read_bytes() == b"new media"


def test_queue_failure_is_retryable_with_original_options(client, db, saved, dispatched):
    track, job, item, sync, source = saved
    for send in dispatched:
        send.side_effect = RuntimeError("broker down")
    p = preview(client, library=True, sync_ids=[sync.id])
    result = commit(client, p)
    assert result["queued"] == 0 and result["dispatch_errors"] == 2
    assert commit(client, p) == result
    db.expire_all()
    assert job.status == item.status == "failed"
    assert job.audio_request["options"] == item.audio_request["options"] == TARGET
    assert all(Path(x.file_path).read_bytes() == b"original" for x in (track, item))
    dispatched[0].side_effect = None
    assert client.post(f"/api/v1/queue/{job.id}/retry").status_code == 200
    assert dispatched[0].call_args.kwargs["task_id"] == job.celery_task_id


@pytest.mark.parametrize("kind", ["library", "sync"])
def test_failed_conversion_leaves_old_audio_playable(client, db, saved, dispatched, kind):
    track, job, item, sync, source = saved
    commit(client, preview(client, library=True, sync_ids=[sync.id]))
    task, target = (
        (download_track, job) if kind == "library" else (download_playlist_sync_track, item)
    )

    def broken(**kwargs):
        (kwargs["base_path"] / "bad.mp3").write_bytes(b"partial")
        raise ValueError("conversion failed")

    with patch("app.services.ytdlp_service.download_track", side_effect=broken):
        with pytest.raises(ValueError, match="conversion failed"):
            task.run(target.id, **({"manual": True} if kind == "sync" else {}))
    db.expire_all()
    assert target.status == "failed"
    assert target.audio_request["options"] == TARGET
    assert Path(track.file_path).read_bytes() == Path(item.file_path).read_bytes() == b"original"
    assert not list(Path(track.file_path).parent.glob(".lmp-*"))
    assert not list(Path(item.file_path).parent.glob(".lmp-*"))


def test_fallback_records_actual_quality_and_format_for_both_paths(client, db, saved, dispatched):
    track, job, item, sync, source = saved
    client.patch("/api/v1/settings", json={"flac_fallback": "mp3"})
    commit(client, preview(client, library=True, sync_ids=[sync.id], audio_format="flac"))

    def fallback(**kwargs):
        return {**output(**{**kwargs, **TARGET}), "fallback_from": "flac"}

    with patch("app.services.ytdlp_service.download_track", side_effect=fallback):
        download_track.run(job.id)
        download_playlist_sync_track.run(item.id, manual=True)
    db.expire_all()
    for row in (
        client.get("/api/v1/tracks").json()[0],
        client.get(f"/api/v1/youtube/syncs/{sync.id}/tracks").json()[0],
    ):
        assert row["fallback_from"] == "flac" and row["file_format"] == "mp3"
        assert row["file_quality"] == "320"
    assert (
        preview(client, library=True, sync_ids=[sync.id], audio_format="flac")["redownload_count"]
        == 2
    )


def test_deleted_library_track_does_not_return_when_worker_finishes(client, db, saved, dispatched):
    track, job, *_ = saved
    original = Path(track.file_path)
    track_id = track.id
    commit(client, preview(client, library=True))

    def remove(**kw):
        client.delete(f"/api/v1/tracks/{track_id}?delete_file=true")
        return output(**kw)

    with patch("app.services.ytdlp_service.download_track", side_effect=remove):
        download_track.run(job.id)
    db.expire_all()
    assert not db.get(Track, track_id)
    assert not original.exists() and list(original.parent.iterdir()) == []


def test_database_failure_restores_previous_file_and_avoids_collisions(db, saved):
    track, job, *_ = saved
    original = Path(track.file_path)
    staging = original.parent / ".tmp"
    staging.mkdir()
    for fmt in ("mp3", "flac"):
        data = output(base_path=staging, audio_format=fmt, audio_quality="320")
        with pytest.raises(RuntimeError):
            with publish_audio(db, track, data, staging):
                assert Path(data["file_path"]).read_bytes() == b"new media"
                raise RuntimeError("database error")
        assert original.read_bytes() == b"original"
        assert not (original.parent / "New title.flac").exists()
    other = original.parent / "New title.flac"
    other.write_bytes(b"other")
    data = output(base_path=staging, audio_format="flac", audio_quality="best")
    with publish_audio(db, track, data, staging):
        assert other.read_bytes() == b"other"
        assert Path(data["file_path"]).name == "New title (1).flac"


def test_shared_media_is_never_overwritten(db, saved):
    track, job, item, *_ = saved
    item.file_path = track.file_path
    db.commit()
    path = Path(track.file_path)
    staging = path.parent / ".tmp"
    staging.mkdir()
    data = output(base_path=staging, audio_format="mp3", audio_quality="320")
    with publish_audio(db, track, data, staging):
        assert Path(data["file_path"]) != path
        assert path.read_bytes() == b"original"


def test_library_live_status_and_file_download_with_japanese_title(client, db, saved, dispatched):
    from urllib.parse import unquote

    track, job, *_ = saved
    track.title = '楽曲名 1 "demo"'
    db.add(Track(youtube_id="other", title="Other", file_path="other.mp3", file_format="mp3"))
    db.commit()
    commit(client, preview(client, track_ids=[track.id]))
    page = client.get(f"/api/v1/tracks?ids={track.id}&ids=9999").json()
    assert len(page) == 1 and page[0]["redownload_status"] == "pending"
    assert page[0]["file_quality"] is None
    file = client.get(f"/api/v1/files/{track.id}/download")
    assert file.status_code == 200 and file.content == b"original"
    assert unquote(file.headers["Content-Disposition"]).endswith(track.title + ".mp3")
    with patch("app.services.ytdlp_service.download_track", side_effect=output):
        download_track.run(job.id)
    db.expire_all()  # The test client reuses a single session across requests.
    updated = client.get(f"/api/v1/tracks/{track.id}").json()
    assert updated["redownload_status"] is None and updated["file_quality"] == "320"
    assert client.get(f"/api/v1/files/{track.id}/download").content == b"new media"


def test_lower_bitrate_warning_only_for_comparable_targets(client, db, saved, dispatched):
    track, job, item, sync, source = saved
    track.file_quality = "320"
    db.commit()
    select = {"library": True, "sync_ids": [sync.id], "audio_quality": "128"}
    assert preview(client, **select)["lower_quality_count"] == 2
    assert preview(client, **{**select, "audio_quality": "192"})["lower_quality_count"] == 1
    assert preview(client, audio_format="flac", **select)["lower_quality_count"] == 0
    assert preview(client, audio_format="m4a", **select)["lower_quality_count"] == 0
    client.patch("/api/v1/settings", json={"flac_fallback": "mp3", "flac_fallback_quality": "256"})
    assert preview(client, audio_format="flac", **select)["fallback_lower_quality_count"] == 1
    assert not any(task.called for task in dispatched)


def test_stale_worker_cannot_publish_or_mark_replacement_failed(client, db, saved, dispatched):
    track, job, *_ = saved
    commit(client, preview(client, library=True))
    original = Path(track.file_path)
    with patch("app.services.ytdlp_service.download_track") as encoder:
        download_track.apply(args=[job.id], task_id="older", throw=True)
    encoder.assert_not_called()
    db.expire_all()
    assert job.status == "pending"
    assert original.read_bytes() == b"original"


def test_concurrent_preview_commits_claim_each_song_once(tmp_path):
    """Even distinct valid previews must not race two workers onto the same file."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.api.audio_redownload import Selection, apply, preview
    from app.api.workspace import TokenInput
    from app.database import Base
    from fastapi import HTTPException
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(
        f"sqlite:///{tmp_path / 'parallel.sqlite'}", connect_args={"check_same_thread": False}
    )
    try:
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, autoflush=False)
        with Session() as db:
            db.add(YoutubePlaylistSync(id=1, playlist_id="sync", playlist_name="sync"))
            db.flush()
            db.add(
                PlaylistSyncTrack(
                    playlist_sync_id=1,
                    youtube_id="first",
                    title="First",
                    file_format="mp3",
                    file_quality="192",
                    file_path="first.mp3",
                    status="complete",
                )
            )
            db.commit()
            selection = Selection(sync_ids=[1], **TARGET)
            first, other = (preview(selection, db)["token"] for _ in range(2))

        barrier = Barrier(3, timeout=10)

        def submit(token):
            with Session() as db:
                barrier.wait()
                try:
                    return apply(TokenInput(token=token), db)
                except HTTPException as exc:
                    return exc.status_code

        with patch("app.api.audio_redownload.dispatch", return_value=0) as dispatch:
            with ThreadPoolExecutor(max_workers=3) as workers:
                results = list(workers.map(submit, [first, other, other]))
        dispatch.assert_called_once()
        assert len(dispatch.call_args.args[1]) == 1
        success = {"queued": 1, "dispatch_errors": 0}
        assert 409 in results and success in results
        assert results[1] == results[2]
    finally:
        engine.dispose()


def test_queue_outage_stops_reconnecting_for_every_song(client, db, saved, dispatched):
    from kombu.exceptions import OperationalError

    track, job, item, sync, source = saved
    dispatched[0].side_effect = OperationalError("unavailable")
    p = preview(client, library=True, sync_ids=[sync.id])
    assert commit(client, p) == {"queued": 0, "dispatch_errors": 2}
    dispatched[0].assert_called_once()
    dispatched[1].assert_not_called()
    db.expire_all()
    assert job.status == item.status == "failed"
    assert job.audio_request["options"] == item.audio_request["options"] == TARGET


def test_cancel_during_encoding_preserves_source_and_discards_late_result(
    client, db, saved, dispatched
):
    track, job, *_ = saved
    job_id = job.id
    commit(client, preview(client, library=True))
    db.expire_all()
    attempt = job.celery_task_id

    def cancel_then_finish(**kw):
        assert client.delete(f"/api/v1/queue/{job_id}").status_code == 204
        return output(**kw)

    with (
        patch("app.tasks.celery_app.celery_app.control.revoke") as revoke,
        patch(
            "app.services.ytdlp_service.download_track", side_effect=cancel_then_finish
        ) as encode,
    ):
        download_track.apply(args=[job_id], task_id=attempt, throw=True)
    encode.assert_called_once()
    revoke.assert_called_once_with(attempt, terminate=False)
    db.expire_all()
    assert job.status == "complete" and job.audio_request is None and job.celery_task_id is None
    assert Path(track.file_path).read_bytes() == b"original"
    assert list(Path(track.file_path).parent.iterdir()) == [Path(track.file_path)]


def test_older_files_without_format_are_selectable_and_video_is_never_audio(client, db, saved):
    track, job, item, sync, source = saved
    track.file_format = item.file_format = None
    db.commit()
    assert client.get(f"/api/v1/tracks/{track.id}").json()["file_format"] == "mp3"
    path = f"/api/v1/youtube/syncs/{sync.id}/tracks/page"
    assert client.get(path).json()["items"][0]["file_format"] == "mp3"
    assert preview(client, library=True, sync_ids=[sync.id])["redownload_count"] == 2
    track.file_path, track.file_format = "old.MP4", "mp3"
    db.commit()
    assert client.get(f"/api/v1/tracks/{track.id}").json()["file_format"] == "mp4"
    assert preview(client, library=True)["excluded_count"] == 1


def test_profile_preview_includes_fallback_policy_and_preserves_playback(
    client, db, saved, dispatched
):
    _, _, item, sync, _ = saved
    base = "/api/v1/workspace/profiles"

    def review():
        return client.post(base + "/-2/preview", json={"sync_ids": [sync.id]}).json()

    def apply(plan):
        return client.post(base + "/apply", json={"token": plan["token"]})

    plan = review()
    assert plan["options"]["flac_fallback"] == "none"
    assert client.patch("/api/v1/settings", json={"flac_fallback": "mp3"}).status_code == 200
    assert apply(plan).status_code == 409
    new = review()
    assert new["options"]["flac_fallback"] == "mp3"
    assert apply(new).json()["queued"] == 1
    db.expire_all()
    assert item.audio_request["options"] == new["options"]
    path = f"/api/v1/youtube/syncs/{sync.id}/tracks/page"
    info = client.get(path).json()["items"][0]
    assert info["status"] == "pending"
    assert client.get(info["stream_url"]).content == b"original"


def test_legacy_flac_bitrate_does_not_trigger_unneeded_profile_redownload(client, db, saved):
    _, _, item, sync, _ = saved
    sync.audio_format = item.file_format = "flac"
    sync.audio_quality = "192"
    item.file_path = "song.flac"
    db.commit()
    profile = "/api/v1/workspace/profiles"
    plan = client.post(profile + "/-2/preview", json={"sync_ids": [sync.id]}).json()
    assert plan["redownload_count"] == 0
    assert client.post(profile + "/apply", json={"token": plan["token"]}).json()["queued"] == 0


def test_redownload_previews_expire_separately_from_durable_imports(client, db, saved, dispatched):
    import json
    from datetime import datetime, timedelta, timezone

    from app.models import AppSetting
    from app.services.workspace_plans import plan_key

    p = preview(client, library=True)
    key = plan_key("redownload", p["token"])
    row = db.get(AppSetting, key)
    data = json.loads(row.value)
    data["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    row.value = json.dumps(data)
    db.commit()
    commit(client, p, 409)
    old = datetime.now(timezone.utc) - timedelta(days=2)
    row.updated_at = old
    db.add(AppSetting(key="plan:old", value='{"kind":"intake"}', updated_at=old))
    db.commit()
    preview(client, library=True)
    db.expire_all()
    assert db.get(AppSetting, key) is None and db.get(AppSetting, "plan:old") is not None
    assert all(not task.called for task in dispatched)


def test_stream_keeps_same_file_after_replacement_and_closes_it(tmp_path):
    import asyncio

    from starlette.requests import Request

    from app.api.stream import _range_response

    async def check():
        path = tmp_path / "music.mp3"
        path.write_bytes(b"original")
        request = Request({"type": "http", "headers": [(b"range", b"bytes=1-")]})
        response = await _range_response(str(path), request)
        replacement = tmp_path / "new.mp3"
        replacement.write_bytes(b"new")
        replacement.replace(path)
        parts = []

        async def send(message):
            if message["type"] == "http.response.body":
                parts.append(message["body"])

        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send)
        assert b"".join(parts) == b"riginal"
        assert response.file.closed
        assert response.headers["Content-Range"] == "bytes 1-7/8"
        assert response.headers["Content-Length"] == "7"

    asyncio.run(check())


def test_replacement_handles_stale_range_and_missing_legacy_format(client, db, saved):
    track, job, item, *_ = saved
    path = Path(track.file_path).with_suffix(".flac")
    path.write_bytes(b"fLaCdata")
    track.file_path, track.file_format = str(path), None
    db.commit()
    url = f"/api/v1/files/{track.id}/download"
    audio = client.get(url, headers={"Range": "bytes=-4"})
    assert audio.status_code == 206 and audio.content == b"data"
    assert audio.headers["Content-Type"] == "audio/flac"
    assert ".flac" in audio.headers["Content-Disposition"]
    assert "no-cache" in audio.headers["Cache-Control"]
    for target in (url, f"/api/v1/youtube/syncs/tracks/{item.id}/stream"):
        for value in ("bytes=9-", "bytes=3-1", "bytes=-0", "bytes=invalid", "bytes=-"):
            response = client.get(target, headers={"Range": value})
            assert response.status_code == 416
            assert response.headers["Content-Range"] == "bytes */8"
