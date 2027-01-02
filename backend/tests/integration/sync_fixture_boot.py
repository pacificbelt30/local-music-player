"""Container-only deterministic media adapter; production Celery/Redis/DB stay real.

Mounted by test_sync_lifecycle.py; never loaded by the application's normal entrypoint.
"""
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx

from app.services import youtube_api_service, ytdlp_service

root = Path('/fixtures')


def api_get(url, *, params, headers):
    # Keep pagination, authentication, quota handling and admission in the
    # production client. Only the external HTTP response is replaced.
    assert headers["Authorization"] == "Bearer fixture-token"
    request = httpx.Request("GET", url)
    endpoint = url.rsplit("/", 1)[-1]
    with (root / "data-api.log").open("a") as log:
        log.write(endpoint + "\n")
    if (root / "quota").exists():
        return httpx.Response(403, request=request, headers={"Retry-After": "4200"},
                              json={"error": {"errors": [{"reason": "quotaExceeded"}]}})
    if endpoint == "playlists":
        items = [{"id": "PLaccount", "snippet": {"title": "My library"},
                  "status": {"privacyStatus": "private"}}]
    elif endpoint == "playlistItems":
        data = json.loads((root / (params["playlistId"] + ".json")).read_text())
        items = [{"snippet": {"title": row["title"], "resourceId": {"videoId": row["youtube_id"]}}}
                 for row in data]
    elif endpoint == "videos":
        items = [{"contentDetails": {"duration": "PT1M"}} for _ in params["id"].split(",")]
    else:
        raise AssertionError(endpoint)
    return httpx.Response(200, json={"items": items}, request=request)


def playlist(url):
    pid = parse_qs(urlparse(url).query)['list'][0]
    entries = json.loads((root / f'{pid}.json').read_text())
    return {'playlist_id':pid,'playlist_title':pid,'entries':entries}


def resolve(url):
    vid = urlparse(url).path.rsplit("/", 1)[-1]
    return [{"id": vid, "title": vid, "url_type": "video"}]


def download(*, youtube_id, base_path, audio_format="mp3", audio_quality="192", progress_hook=None,
             flac_fallback="none", flac_fallback_quality="320", **kwargs):
    with (root / 'timings.jsonl').open('a') as log:
        log.write(json.dumps({'id': youtube_id, 'time': time.monotonic()}) + '\n')
    with (root/'events.jsonl').open('a') as file:
        file.write(json.dumps({'id':youtube_id,'event':'start'})+'\n')
    deadline = time.monotonic()+90
    while (root/f'hold-{youtube_id}').exists() or (root / 'hold-all').exists():
        if time.monotonic()>deadline: raise TimeoutError('fixture gate not released')
        if progress_hook: progress_hook({'status':'downloading','total_bytes':100,'downloaded_bytes':10})
        time.sleep(.1)
    if (root / f"refuse-{youtube_id}").exists():
        raise RuntimeError("ERROR: unable to download video data: HTTP Error 403: Forbidden")
    source = Path(base_path) / "source.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=0.6", "-y", str(source)], check=True)
    # Only the network source and a deliberately missing FLAC codec are synthetic.
    original = ytdlp_service._codec_args_for
    def codec(fmt, rate):
        if fmt == "flac" and (root / f"no-flac-{youtube_id}").exists():
            return ["-c:a", "missing_test_encoder"]
        return original(fmt, rate)
    ytdlp_service._codec_args_for = codec
    try:
        output, metadata = ytdlp_service._convert_audio(
            source, Path(base_path), audio_format, audio_quality, kwargs["gain_percent"],
            kwargs["silence_trim_start_secs"], kwargs["silence_trim_end_secs"],
            kwargs["ffmpeg_threads"], kwargs["ffmpeg_memory_limit_mb"], kwargs["ffmpeg_concurrent_processes"],
            flac_fallback, flac_fallback_quality,
        )
    finally:
        ytdlp_service._codec_args_for = original
        source.unlink()
    path = output.rename(Path(base_path) / f"{youtube_id}{output.suffix}")
    with (root/'events.jsonl').open('a') as file:
        file.write(json.dumps({'id':youtube_id,'event':'end'})+'\n')
    return {"title": youtube_id, "file_path": str(path), "file_size_bytes": path.stat().st_size, **metadata}


ytdlp_service.get_playlist_info = playlist
ytdlp_service.resolve_url = resolve
ytdlp_service.download_track = download
youtube_api_service.httpx = SimpleNamespace(
    get=api_get, HTTPStatusError=httpx.HTTPStatusError, RequestError=httpx.RequestError,
)

if sys.argv[1] == 'api':
    import uvicorn
    uvicorn.run('app.main:app',host='0.0.0.0',port=8000)
else:
    from app.tasks.celery_app import celery_app
    node = sys.argv[1]
    queues, concurrency = ("playlist-api", 1) if node == "playlists" else ("downloads,scheduler", 2)
    celery_app.worker_main(['worker', '--loglevel=INFO', f'--concurrency={concurrency}',
                            '-Q', queues, f'--hostname=fixture@{node}'])
