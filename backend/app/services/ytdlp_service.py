import json
import math
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import yt_dlp

from app.config import settings


AUDIO_FORMATS = ("mp3", "flac", "aac", "ogg", "m4a")
VIDEO_FORMATS = ("mp4", "webm")

# One layer owns retries: Celery rechecks the shared YouTube pause before
# trying again. Never accept an incomplete stream when a fragment is refused.
YOUTUBE_REQUEST_OPTIONS = {
    "sleep_interval_requests": 1,
    "concurrent_fragment_downloads": 1,
    "retries": 0,
    "extractor_retries": 0,
    "fragment_retries": 0,
    "skip_unavailable_fragments": False,
}


def _effective_ffmpeg_threads(ffmpeg_threads: int | None = None) -> int:
    return settings.ffmpeg_threads if ffmpeg_threads is None else ffmpeg_threads


def _effective_ffmpeg_memory_limit_mb(
    memory_limit_mb: int | None = None,
    concurrent_processes: int | None = None,
) -> int:
    total_limit_mb = settings.ffmpeg_memory_limit_mb if memory_limit_mb is None else memory_limit_mb
    if total_limit_mb <= 0:
        return 0

    process_count = settings.celery_worker_concurrency if concurrent_processes is None else concurrent_processes
    if process_count <= 1:
        return total_limit_mb

    return max(1, math.floor(total_limit_mb / process_count))


def _ffmpeg_memory_preexec(
    memory_limit_mb: int | None = None,
    concurrent_processes: int | None = None,
):
    limit_mb = _effective_ffmpeg_memory_limit_mb(memory_limit_mb, concurrent_processes)
    if limit_mb <= 0:
        return None

    def apply_limit() -> None:
        import resource

        limit_bytes = limit_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))

    return apply_limit


@contextmanager
def _limited_ffmpeg_location(
    memory_limit_mb: int | None = None,
    concurrent_processes: int | None = None,
) -> Iterator[str | None]:
    limit_mb = _effective_ffmpeg_memory_limit_mb(memory_limit_mb, concurrent_processes)
    if limit_mb <= 0:
        yield None
        return

    real_ffmpeg = shutil.which("ffmpeg")
    if not real_ffmpeg:
        yield None
        return

    with tempfile.TemporaryDirectory(prefix="limited-ffmpeg-") as tmpdir:
        wrapper = Path(tmpdir) / "ffmpeg"
        wrapper.write_text(
            "#!/bin/sh\n"
            f"ulimit -v {limit_mb * 1024} || exit 125\n"
            f"exec {shlex.quote(real_ffmpeg)} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        yield str(wrapper)


def is_video_format(audio_format: str) -> bool:
    return audio_format in VIDEO_FORMATS


def _postprocessors_for(video_format: str) -> list[dict]:
    # yt-dlp spells the option "preferedformat".
    return [{"key": "FFmpegVideoRemuxer", "preferedformat": video_format}]


def _silence_trim_filter(
    start_secs: float,
    end_secs: float,
    threshold_db: str = "-50dB",
    include_end_trim: bool = True,
) -> str | None:
    # start_periods=1 only ever matches the very first silence run, so reversing
    # the audio lets the same trick trim trailing silence without touching
    # silence elsewhere in the track.
    #
    # start_silence (not start_duration) is what caps how much leading silence
    # survives: it keeps up to that many seconds of whatever silence is there
    # and removes only the excess, so a run shorter than it is left untouched.
    # start_duration instead gates how long non-silence must hold before the
    # trim stops, so using it as the threshold would keep eating into actual
    # sound whenever the track starts with a quiet passage shorter than that.
    parts: list[str] = []
    if start_secs > 0:
        parts.append(
            f"silenceremove=start_periods=1:start_silence={start_secs}:"
            f"start_threshold={threshold_db}:detection=peak"
        )
    if include_end_trim and end_secs > 0:
        parts.append("areverse")
        parts.append(
            f"silenceremove=start_periods=1:start_silence={end_secs}:"
            f"start_threshold={threshold_db}:detection=peak"
        )
        parts.append("areverse")
    return ",".join(parts) if parts else None


def _codec_args_for(audio_format: str, quality: str | None = None) -> list[str]:
    if audio_format == "flac":
        return ["-codec:a", "flac"]
    codec = {"aac": "aac", "m4a": "aac", "ogg": "libvorbis"}.get(audio_format, "libmp3lame")
    args = ["-codec:a", codec]
    if quality and quality != "best":
        # High nominal rates are unsupported by the mono Vorbis encoder.
        if codec == "libvorbis" and int(quality) >= 192:
            args += ["-ac", "2"]
        return [*args, "-b:a", f"{quality}k"]
    if quality == "best":
        return [*args, "-q:a", {"libmp3lame": "0", "aac": "4", "libvorbis": "10"}[codec]]
    # Old library files have no stored quality. Keep the old trim defaults.
    if codec == "aac":
        return [*args, "-b:a", "192k"]
    return [*args, "-q:a", "5" if codec == "libvorbis" else "2"]


def _rate_filter(fmt, quality):
    # MPEG-2 Layer III silently caps bitrate at 160 kbps. Low sample rates
    # also restrict the Vorbis encoder. Let FFmpeg keep every compatible rate.
    if quality and quality.isdigit() and (fmt == "ogg" or (fmt == "mp3" and int(quality) > 160)):
        return "aresample,aformat=sample_rates=32000|44100|48000"
    return None


def retrim_audio_file(
    file_path: str,
    audio_format: str,
    silence_trim_start_secs: float,
    silence_trim_end_secs: float,
    ffmpeg_threads: int | None = None,
    ffmpeg_memory_limit_mb: int | None = None,
    ffmpeg_concurrent_processes: int | None = None,
    audio_quality: str | None = None,
) -> int | None:
    """Re-apply the silence-trim filter directly to an already-downloaded audio
    file in place, without redownloading from YouTube. Only safe when the trim
    seconds were decreased: the now-qualifying short silence is still physically
    present at the edges of the local file, since the previous (larger) setting
    never removed it. Returns the new file size, or None if nothing was done.
    """
    trim_filter = _silence_trim_filter(silence_trim_start_secs, silence_trim_end_secs)
    if not trim_filter or audio_format in VIDEO_FORMATS:
        return None

    path = Path(file_path)
    if not path.exists():
        return None

    rate_filter = _rate_filter(audio_format, audio_quality)
    if rate_filter:
        trim_filter += "," + rate_filter
    tmp_path = path.with_suffix(f".trim{path.suffix}")
    effective_threads = _effective_ffmpeg_threads(ffmpeg_threads)
    cmd = [
        "ffmpeg", "-y", "-i", str(path),
        "-threads", str(effective_threads if effective_threads >= 0 else 0),
        "-af", trim_filter,
        *_codec_args_for(audio_format, audio_quality),
        str(tmp_path),
    ]
    try:
        subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            preexec_fn=_ffmpeg_memory_preexec(ffmpeg_memory_limit_mb, ffmpeg_concurrent_processes),
        )
    except subprocess.CalledProcessError:
        tmp_path.unlink(missing_ok=True)
        raise
    tmp_path.replace(path)
    return path.stat().st_size


def _format_selector(audio_format: str) -> str:
    if audio_format in VIDEO_FORMATS:
        return f"bestvideo[ext={audio_format}]+bestaudio/bestvideo+bestaudio/best"
    return "bestaudio/best"


def _download_postprocessor_args(
    is_video: bool,
    gain_percent: float,
    silence_trim_start_secs: float,
    silence_trim_end_secs: float,
    ffmpeg_threads: int | None = None,
    include_end_trim: bool = True,
    rate_filter: str | None = None,
) -> list[str]:
    ffmpeg_args: list[str] = []
    effective_threads = _effective_ffmpeg_threads(ffmpeg_threads)
    if effective_threads >= 0:
        ffmpeg_args.extend(["-threads", str(effective_threads)])

    # Video downloads are stream-copied (no re-encode), so audio filters
    # cannot be applied there.
    audio_filters: list[str] = []
    if not is_video:
        if gain_percent > 0:
            audio_filters.append(f"volume={1 + (gain_percent / 100):.4f}")
        trim_filter = _silence_trim_filter(
            silence_trim_start_secs,
            silence_trim_end_secs,
            include_end_trim=include_end_trim,
        )
        if trim_filter:
            audio_filters.append(trim_filter)
        if rate_filter:
            audio_filters.append(rate_filter)

    if audio_filters:
        ffmpeg_args.extend(["-af", ",".join(audio_filters)])
    return ffmpeg_args


class AudioConversionError(ValueError):
    """A downloaded source could not be converted into a usable audio file."""


def _probe_audio(path: Path, fmt: str) -> int | None:
    """Verify the actual output, including the container and the first audio stream."""
    try:
        if not path.is_file() or not path.stat().st_size:
            raise AudioConversionError(f"{fmt.upper()} の出力が空です")
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name,bit_rate:format=format_name,duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60, check=True,
        )
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        expected = {"ogg": "vorbis", "m4a": "aac"}.get(fmt, fmt)
        if (stream["codec_name"] != expected or fmt not in data["format"]["format_name"].split(",")
                or not 0 < float(data["format"]["duration"]) < math.inf):
            raise AudioConversionError(f"{fmt.upper()} の形式または再生時間が不正です")
        bitrate = stream.get("bit_rate")
        return round(int(bitrate) / 1000) if bitrate and str(bitrate).isdigit() else None
    except AudioConversionError:
        raise
    except (KeyError, IndexError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
        raise AudioConversionError(f"{fmt.upper()} の音声を確認できませんでした") from exc


def _encode_audio(source, output, fmt, quality, gain, start, end, threads, memory, concurrency):
    args = _download_postprocessor_args(
        False, gain, start, end, threads, rate_filter=_rate_filter(fmt, quality),
    )
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y", "-i", str(source),
        "-map", "0:a:0", "-vn", *args, *_codec_args_for(fmt, quality), str(output),
    ]
    try:
        subprocess.run(
            command, capture_output=True, check=True, timeout=21600,
            preexec_fn=_ffmpeg_memory_preexec(memory, concurrency),
        )
    except subprocess.CalledProcessError as exc:
        message = (exc.stderr or b"").decode(errors="replace").strip()
        # A different codec cannot fix a bad download, storage or permissions.
        for error in ("no space left", "disk quota", "permission denied", "read-only file",
                      "input/output error", "invalid data found", "matches no streams",
                      "error opening input", "no such file", "error while decoding"):
            if error in message.lower():
                raise OSError(f"音源の読み込みか保存に失敗しました。{message[-240:]}") from exc
        raise AudioConversionError(f"{fmt.upper()} 変換失敗。{message[-240:]}") from exc
    return _probe_audio(output, fmt)


def _convert_audio(source, directory, fmt, quality, gain, start, end, threads, memory, concurrency,
                   fallback, fallback_quality):
    # Reuse the same original for every attempt, never a previous lossy encode.
    def convert(target, rate):
        output = directory / f"encoded.{target}"
        # The reverse filter buffers the whole track. Retry just the conversion
        # without the trailing trim if a long track exhausts FFmpeg's memory.
        for tail in ([end, 0] if end > 0 else [0]):
            try:
                bitrate = _encode_audio(source, output, target, rate, gain, start, tail,
                                        threads, memory, concurrency)
                return output, {
                    "file_format": target, "file_quality": "best" if target == "flac" else rate,
                    "file_bitrate_kbps": bitrate, "fallback_from": fmt if target != fmt else None,
                }
            except AudioConversionError:
                output.unlink(missing_ok=True)
                if not tail:
                    raise

    try:
        return convert(fmt, quality)
    except AudioConversionError as exc:
        if fmt != "flac" or fallback == "none":
            raise
        try:
            return convert(fallback, fallback_quality)
        except AudioConversionError as second:
            raise AudioConversionError(f"FLACと代替の{fallback.upper()}の変換に失敗しました。{second}") from exc


def _download_audio(url, dest, options, fmt, quality, gain, start, end, threads, memory, concurrency,
                    fallback, fallback_quality):
    # yt-dlp's extract-audio can skip processing when the codec already
    # matches. Download once into a clean workspace and encode exactly once.
    if fmt not in AUDIO_FORMATS or fallback not in ("none", "mp3", "aac", "m4a", "ogg"):
        raise ValueError("音声形式を確認してください")
    with tempfile.TemporaryDirectory(prefix=".encode-", dir=dest) as staging:
        directory = Path(staging)
        options["outtmpl"] = str(directory / "source.%(ext)s")
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
            source = Path(ydl.prepare_filename(info))
        if source.parent.resolve() != directory.resolve() or not source.is_file() or not source.stat().st_size:
            raise ValueError("元の音声ファイルを取得できませんでした")
        output, metadata = _convert_audio(source, directory, fmt, quality, gain, start, end,
                                          threads, memory, concurrency, fallback, fallback_quality)
        title = info.get("title") or info["id"]
        filename = yt_dlp.utils.sanitize_filename(title) or info["id"]
        # Reserve room for extensions and collision suffixes on common filesystems.
        filename = filename.encode("utf-8")[:230].decode("utf-8", "ignore") or "audio"
        target = dest / (filename + output.suffix)
        output.replace(target)
        return info, target, metadata


def get_playlist_info(url: str) -> dict:
    """Fetch playlist metadata and all entries without downloading."""
    if os.environ.get("YTDLP_CHILD") != "1":
        from app.services.ytdlp_process import call
        return call("get_playlist_info", {"url": url}, timeout=180)
    ydl_opts = {
        **YOUTUBE_REQUEST_OPTIONS,
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "dump_single_json": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if info.get("_type") not in ("playlist", "channel"):
        raise ValueError("URL must be a YouTube playlist")

    entries = []
    for i, entry in enumerate(info.get("entries") or []):
        if not entry or not entry.get("id"):
            continue
        thumbnails = entry.get("thumbnails") or []
        thumbnail_url = thumbnails[-1].get("url") if thumbnails else None
        entries.append({
            "youtube_id": entry["id"],
            "title": entry.get("title", "Unknown"),
            "artist": entry.get("uploader") or entry.get("channel"),
            "duration_secs": entry.get("duration"),
            "position": entry.get("playlist_index", i + 1),
            "thumbnail_url": thumbnail_url,
        })

    return {
        "playlist_id": info.get("id", ""),
        "playlist_title": info.get("title", ""),
        "entries": entries,
    }


def resolve_url(url: str) -> list[dict[str, Any]]:
    """Return a flat list of {id, title, url_type} dicts without downloading."""
    if os.environ.get("YTDLP_CHILD") != "1":
        from app.services.ytdlp_process import call
        return call("resolve_url", {"url": url}, timeout=180)
    ydl_opts = {
        **YOUTUBE_REQUEST_OPTIONS,
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "dump_single_json": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    entries = []
    url_type = "video"

    if info.get("_type") in ("playlist", "channel"):
        url_type = info.get("_type", "playlist")
        for entry in info.get("entries", []):
            if entry and entry.get("id"):
                entries.append({
                    "id": entry["id"],
                    "title": entry.get("title", "Unknown"),
                    "url_type": url_type,
                    "playlist_title": info.get("title"),
                })
    else:
        entries.append({
            "id": info["id"],
            "title": info.get("title", "Unknown"),
            "url_type": "video",
            "playlist_title": None,
        })

    return entries


def download_track(
    youtube_id: str,
    audio_format: str,
    audio_quality: str,
    gain_percent: float,
    silence_trim_start_secs: float = 0.0,
    silence_trim_end_secs: float = 0.0,
    progress_hook: Callable[[dict], None] | None = None,
    base_path: Path | None = None,
    ffmpeg_threads: int | None = None,
    ffmpeg_memory_limit_mb: int | None = None,
    ffmpeg_concurrent_processes: int | None = None,
    flac_fallback: str = "none",
    flac_fallback_quality: str = "320",
) -> dict[str, Any]:
    """Download a single track. Returns metadata dict on success."""
    if os.environ.get("YTDLP_CHILD") != "1":
        arguments = dict(locals())
        arguments.pop("progress_hook")
        from app.services.ytdlp_process import call
        return call("download_track", arguments, progress_hook=progress_hook, timeout=21600)
    dest = base_path or settings.downloads_path
    dest.mkdir(parents=True, exist_ok=True)
    url = f"https://www.youtube.com/watch?v={youtube_id}"
    options: dict[str, Any] = {
        "format": _format_selector(audio_format),
        "writeinfojson": False,
        "writethumbnail": False,
        **YOUTUBE_REQUEST_OPTIONS,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    if progress_hook:
        options["progress_hooks"] = [progress_hook]

    with _limited_ffmpeg_location(ffmpeg_memory_limit_mb, ffmpeg_concurrent_processes) as location:
        if location:
            options["ffmpeg_location"] = location
        if is_video_format(audio_format):
            options.update(
                outtmpl=str(dest / "%(title)s.%(ext)s"),
                postprocessors=_postprocessors_for(audio_format),
                merge_output_format=audio_format,
                postprocessor_args=_download_postprocessor_args(True, 0, 0, 0, ffmpeg_threads),
            )
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=True)
            title = yt_dlp.utils.sanitize_filename(info.get("title") or youtube_id)
            file_path = dest / f"{title}.{audio_format}"
            output = {"file_format": audio_format, "file_quality": None,
                      "file_bitrate_kbps": None, "fallback_from": None}
        else:
            info, file_path, output = _download_audio(
                url, dest, options, audio_format, audio_quality, gain_percent,
                silence_trim_start_secs, silence_trim_end_secs, ffmpeg_threads,
                ffmpeg_memory_limit_mb, ffmpeg_concurrent_processes, flac_fallback, flac_fallback_quality,
            )

    return {
        "youtube_id": youtube_id,
        "title": info.get("title") or youtube_id,
        "artist": info.get("uploader") or info.get("channel") or "Unknown",
        "album": info.get("playlist_title"),
        "duration_secs": info.get("duration"),
        "file_path": str(file_path),
        **output,
        "file_size_bytes": file_path.stat().st_size if file_path.exists() else None,
        "thumbnail_path": None,
    }
