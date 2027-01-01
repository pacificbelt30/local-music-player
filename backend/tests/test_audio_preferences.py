"""Quality settings and the editable presets share the same supported values."""

import pytest
from app.models import YoutubePlaylistSync
from app.schemas import (
    UrlSourceCreate,
    YoutubePlaylistSyncCreate,
    YoutubePlaylistSyncUpdate,
)


@pytest.mark.parametrize("quality", ["96", "128", "160", "192", "224", "256", "320", "best"])
def test_quality_is_supported_in_all_addition_paths(client, quality):
    assert (
        UrlSourceCreate(url="https://youtu.be/example", audio_quality=quality).audio_quality
        == quality
    )
    assert YoutubePlaylistSyncCreate(audio_quality=quality).audio_quality == quality
    assert YoutubePlaylistSyncUpdate(audio_quality=quality).audio_quality == quality
    values = {
        "default_audio_format": "mp3",
        "default_audio_quality": quality,
        "flac_fallback": "mp3",
        "flac_fallback_quality": quality,
    }
    assert client.patch("/api/v1/settings", json=values).status_code == 200
    saved = client.get("/api/v1/settings").json()
    assert all(saved[key] == value for key, value in values.items())


@pytest.mark.parametrize(
    "bad",
    [
        {"flac_fallback": "flac"},
        {"flac_fallback": "webm"},
        {"flac_fallback_quality": "400"},
        {"default_audio_quality": "384"},
    ],
)
def test_invalid_settings_do_not_change_defaults(client, bad):
    before = client.get("/api/v1/settings").json()
    assert before["flac_fallback"] == "none"
    assert before["flac_fallback_quality"] == "320"
    assert client.patch("/api/v1/settings", json=bad).status_code == 422
    assert client.get("/api/v1/settings").json() == before


@pytest.mark.parametrize("key", [-1, -2, -3])
def test_edit_and_reset_builtin_preserves_identity_and_existing_sync(client, db, key):
    root = "/api/v1/workspace/profiles"

    def read():
        return next(p for p in client.get(root).json() if p["id"] == key)

    original = read()
    row = YoutubePlaylistSync(
        playlist_id="sample",
        playlist_name="Example",
        profile_id=key,
        profile_name=original["name"],
        audio_format="mp3",
        audio_quality="192",
    )
    db.add(row)
    db.commit()
    result = client.put(
        f"{root}/{key}", json={"name": "Test", "audio_format": "mp3", "audio_quality": "256"}
    )
    assert result.status_code == 200
    assert result.json() == read()
    assert read()["name"] == original["name"] and read()["customized"]
    assert read()["audio_format"] == "mp3" and read()["audio_quality"] == "256"
    db.refresh(row)
    assert row.audio_quality == "192"
    assert client.delete(f"{root}/{key}").status_code == 404
    assert client.post(f"{root}/{key}/reset").json() == original
    assert read() == original
    assert client.post(f"{root}/99/reset").status_code == 404


def test_flac_has_no_numeric_bitrate_even_if_only_the_format_is_changed(client, db):
    from app.services.download_preferences import apply_download_defaults

    settings = client.patch("/api/v1/settings", json={"default_audio_format": "flac"}).json()
    assert settings["default_audio_quality"] == "best"
    created = apply_download_defaults(UrlSourceCreate(url="https://youtu.be/example"), db)
    assert (created.audio_format, created.audio_quality) == ("flac", "best")
    profile = client.post(
        "/api/v1/workspace/profiles", json={"name": "Hi", "audio_format": "flac"}
    ).json()
    assert profile["audio_quality"] == "best"
    row = YoutubePlaylistSync(
        playlist_id="sync", playlist_name="Audio", audio_format="mp3", audio_quality="128"
    )
    db.add(row)
    db.commit()
    updated = client.patch(f"/api/v1/youtube/syncs/{row.id}", json={"audio_format": "flac"}).json()
    assert updated["audio_quality"] == "best"
    assert client.get("/api/v1/settings").json()["default_audio_quality"] == "best"
