import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import aiofiles
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Track
from app.services.audio_files import saved_format

router = APIRouter(tags=["stream"])

CHUNK_SIZE = 1024 * 1024  # 1 MB


class _MediaResponse(StreamingResponse):
    """Keep the same file open across an atomic song replacement and a disconnect."""

    def __init__(self, file, start, length, **kwargs):
        self.file = file

        async def generate():
            if start:
                await file.seek(start)
            remaining = length
            while remaining > 0:
                chunk = await file.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

        super().__init__(generate(), **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.file.close()


def _byte_range(value: str, size: int) -> tuple[int, int]:
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value.strip())
    if not match:
        raise ValueError
    first, last = match.groups()
    if not first:
        start, end = max(0, size - int(last)), size - 1
    else:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    if start > end:
        raise ValueError
    return start, end


async def _range_response(file_path: str, request: Request, filename: str | None = None) -> Response:
    try:
        file = await aiofiles.open(file_path, "rb")
    except (FileNotFoundError, IsADirectoryError):
        raise HTTPException(status_code=404, detail="File not found on disk")
    try:
        # A same-format replacement can happen between creating the response
        # and sending its first byte. Stat the open descriptor, not the path.
        size = os.fstat(file.fileno()).st_size
        return _media_response(file, file_path, size, request.headers.get("range"), filename)
    except BaseException:
        await file.close()
        raise


def _media_response(file, file_path, file_size, range_header, filename):
    ext = Path(file_path).suffix.lower()
    content_type_map = {
        ".mp3": "audio/mpeg",
        ".flac": "audio/flac",
        ".aac": "audio/aac",
        ".ogg": "audio/ogg",
        ".m4a": "audio/mp4",
        ".mp4": "video/mp4",
        ".webm": "video/webm",
    }
    content_type = content_type_map.get(ext, "audio/mpeg")

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(file_size),
        # Replacements keep the same track ID and URL.
        "Cache-Control": "private, no-cache",
    }

    if filename:
        # Keep Japanese titles and the new extension intact in browser downloads.
        encoded = quote(filename, safe="")
        if encoded == filename:
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        else:
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded}"

    start, end = 0, file_size - 1
    if range_header:
        try:
            start, end = _byte_range(range_header, file_size)
        except ValueError:
            # An old seek offset can exceed the size of a newly encoded file.
            raise HTTPException(416, headers={"Content-Range": f"bytes */{file_size}"})
        headers["Content-Length"] = str(end - start + 1)
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    return _MediaResponse(
        file, start, end - start + 1, status_code=206 if range_header else 200,
        media_type=content_type, headers=headers,
    )


@router.get("/stream/{track_id}")
async def stream_track(track_id: int, request: Request, db: Session = Depends(get_db)):
    track = db.get(Track, track_id)
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")

    # Increment play count
    track.play_count += 1
    track.last_played_at = datetime.now(timezone.utc)
    db.commit()

    return await _range_response(track.file_path, request)


@router.get("/thumbnails/{track_id}")
async def get_thumbnail(track_id: int, db: Session = Depends(get_db)):
    track = db.get(Track, track_id)
    if not track or not track.thumbnail_path:
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    if not os.path.exists(track.thumbnail_path):
        raise HTTPException(status_code=404, detail="Thumbnail file not found on disk")

    ext = Path(track.thumbnail_path).suffix.lower()
    content_type = {"jpg": "image/jpeg", ".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
    return FileResponse(track.thumbnail_path, media_type=content_type, headers={"Cache-Control": "public, max-age=86400"})


@router.get("/files/{track_id}/download")
async def download_file(track_id: int, request: Request, db: Session = Depends(get_db)):
    track = db.get(Track, track_id)
    if not track:
        raise HTTPException(status_code=404, detail="Track not found")

    filename = f"{track.title}.{saved_format(track) or 'mp3'}"
    return await _range_response(track.file_path, request, filename=filename)
