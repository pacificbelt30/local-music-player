"""Exercise output codecs with generated local audio, without using YouTube."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yt_dlp
from app.services import ytdlp_service as service


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("audio") / "fixture.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1.5:sample_rate=44100",
            "-ac",
            "1",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            str(path),
        ],
        check=True,
        timeout=15,
    )
    return path


@pytest.fixture
def local_source(clip, monkeypatch):
    calls = []

    def local(options):
        calls.append(options)
        source = Path(options["outtmpl"].replace("%(ext)s", "m4a"))
        source.write_bytes(clip.read_bytes())
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.prepare_filename.return_value = str(source)
        ydl.extract_info.return_value = {"id": "sample", "title": "Sample", "duration": 1.5}
        return ydl

    monkeypatch.setattr(service.yt_dlp, "YoutubeDL", local)
    return calls


@pytest.mark.parametrize(
    "fmt,quality",
    [
        ("mp3", "96"),
        ("mp3", "128"),
        ("mp3", "160"),
        ("mp3", "192"),
        ("mp3", "224"),
        ("mp3", "256"),
        ("mp3", "320"),
        ("mp3", "best"),
        ("flac", "best"),
        ("m4a", "256"),
        ("aac", "320"),
        ("ogg", "320"),
        ("m4a", "best"),
        ("aac", "best"),
        ("ogg", "best"),
    ],
)
def test_real_encoders_from_same_mono_source(tmp_path, local_source, fmt, quality):
    result = service.download_track("sample", fmt, quality, 0, base_path=tmp_path)
    output = Path(result["file_path"])
    assert output.is_file() and output.suffix == "." + fmt
    assert result["file_size_bytes"] == output.stat().st_size > 0
    assert result["file_format"] == fmt and result["file_quality"] == quality
    assert result["fallback_from"] is None
    if fmt == "mp3" and quality != "best":
        assert result["file_bitrate_kbps"] == int(quality)
    assert len(local_source) == 1
    assert sorted(tmp_path.iterdir()) == [output]


def test_fallback_reuses_source_once_and_only_publishes_success(
    tmp_path, local_source, monkeypatch
):
    real = service._encode_audio
    attempts = []

    def failing(source, target, fmt, quality, *args):
        attempts.append((source, fmt, quality))
        if fmt == "flac":
            target.write_bytes(b"incomplete")
            raise service.AudioConversionError("flac unavailable")
        return real(source, target, fmt, quality, *args)

    monkeypatch.setattr(service, "_encode_audio", failing)
    out = service.download_track(
        "sample",
        "flac",
        "best",
        0,
        base_path=tmp_path,
        flac_fallback="mp3",
        flac_fallback_quality="256",
    )
    assert len(local_source) == 1
    assert attempts[0][0] == attempts[1][0]
    assert out["fallback_from"] == "flac"
    assert out["file_format"] == "mp3" and out["file_quality"] == "256"
    assert out["file_bitrate_kbps"] == 256
    assert list(tmp_path.iterdir()) == [tmp_path / "Sample.mp3"]


@pytest.mark.parametrize(
    "failure", ["network", "disk", "no_fallback", "both", "bad_output", "empty_source"]
)
def test_failure_never_publishes_a_partial_or_unrequested_file(
    tmp_path, local_source, monkeypatch, failure
):
    original = tmp_path / "Sample.flac"
    original.write_bytes(b"old")
    attempts = []
    if failure == "network":
        monkeypatch.setattr(
            service.yt_dlp, "YoutubeDL", MagicMock(side_effect=yt_dlp.utils.DownloadError("403"))
        )
    if failure == "empty_source":
        monkeypatch.setattr(service.yt_dlp, "YoutubeDL", MagicMock())

    def fail(cmd, **kwargs):
        attempts.append(cmd)
        if failure == "disk":
            raise subprocess.CalledProcessError(1, cmd, stderr=b"No space left on device")
        if failure == "bad_output":
            Path(cmd[-1]).write_bytes(b"")
            return
        raise subprocess.CalledProcessError(1, cmd, stderr=b"Unknown encoder")

    monkeypatch.setattr(service.subprocess, "run", fail)
    with pytest.raises((yt_dlp.utils.DownloadError, OSError, ValueError)):
        service.download_track(
            "sample",
            "flac",
            "best",
            0,
            base_path=tmp_path,
            flac_fallback="none" if failure == "no_fallback" else "mp3",
        )
    assert len(attempts) == {"network": 0, "empty_source": 0, "both": 2, "bad_output": 2}.get(
        failure, 1
    )
    assert original.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [original]


def test_ffprobe_rejects_wrong_codec_and_corrupt_output(clip, tmp_path):
    with pytest.raises(service.AudioConversionError):
        service._probe_audio(clip, "flac")
    broken = tmp_path / "broken.flac"
    broken.write_bytes(b"garbage")
    with pytest.raises(service.AudioConversionError):
        service._probe_audio(broken, "flac")


def test_local_retrim_honors_recorded_bitrate(tmp_path, local_source):
    result = service.download_track("sample", "mp3", "320", 0, base_path=tmp_path)
    path = Path(result["file_path"])
    assert service.retrim_audio_file(str(path), "mp3", 0.1, 0.1, audio_quality="320")
    assert service._probe_audio(path, "mp3") == 320


@pytest.mark.parametrize(
    "fmt,rate,source_hz,expected_hz",
    [
        ("mp3", "320", 16000, 32000),
        ("mp3", "192", 24000, 32000),
        ("mp3", "320", 44100, 44100),
        ("mp3", "320", 48000, 48000),
        ("ogg", "192", 32000, 32000),
        ("ogg", "320", 22050, 32000),
        ("flac", "best", 22050, 22050),
    ],
)
def test_low_sample_rate_sources_honor_mp3_and_ogg_rates(
    tmp_path, fmt, rate, source_hz, expected_hz
):
    source, dest = tmp_path / "source.wav", tmp_path / ("result." + fmt)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=duration=1:sample_rate={source_hz}",
            str(source),
        ],
        check=True,
        timeout=15,
    )
    measured = service._encode_audio(source, dest, fmt, rate, 0, 0, 0, 1, 0, 1)
    if fmt != "flac":
        assert measured == int(rate)
    hz = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=sample_rate",
            "-of",
            "csv=p=0",
            str(dest),
        ],
        text=True,
        timeout=15,
    )
    assert int(hz) == expected_hz


def test_unknown_duration_cannot_be_published(tmp_path, monkeypatch):
    output = tmp_path / "audio.flac"
    output.write_bytes(b"invalid")
    probe = MagicMock(
        stdout='{"streams":[{"codec_name":"flac"}],"format":{"format_name":"flac","duration":"N/A"}}'
    )
    monkeypatch.setattr(service.subprocess, "run", MagicMock(return_value=probe))
    with pytest.raises(service.AudioConversionError):
        service._probe_audio(output, "flac")
