"""Publish a validated replacement alongside the user's other media."""

import os
import shutil
from contextlib import contextmanager
from pathlib import Path

from app.config import settings
from app.models import PlaylistSyncTrack, Track


def saved_format(record):
    """Pre-migration tracks may have only a filename. Never treat video as audio."""
    ext = Path(record.file_path).suffix[1:].lower() if record.file_path else None
    if ext in ("mp4", "webm"):
        return ext
    return record.file_format.lower() if record.file_format else ext


def is_shared(db, path, record):
    for model in (Track, PlaylistSyncTrack):
        q = db.query(model.id).filter(model.file_path == str(path))
        if isinstance(record, model):
            q = q.filter(model.id != record.id)
        if q.first():
            return True
    return False


def existing_directory(track, default):
    """Reuse the registered folder only when it is inside the managed root."""
    if track and track.file_path:
        parent = Path(track.file_path).parent
        if parent.resolve().is_relative_to(settings.downloads_path.resolve()) and parent.is_dir():
            return parent
    return default


@contextmanager
def publish_audio(db, record, metadata, staging):
    """Keep the previous file until the DB update commits, even for equal formats."""
    staged = Path(metadata["file_path"])
    folder = staging.parent
    ext = "." + metadata["file_format"]
    if (
        staged.parent != staging
        or staged.is_symlink()
        or not staged.is_file()
        or not staged.stat().st_size
        or staged.suffix != ext
    ):
        raise ValueError("変換後のファイルを確認できません。現在のファイルを維持します。")

    previous = Path(record.file_path) if record.file_path else None
    replace = (
        previous
        and previous.parent == folder
        and previous.suffix.lower() == ext
        and not previous.is_symlink()
        and previous.is_file()
        and not is_shared(db, previous, record)
    )
    backup = staging / ".previous"
    if replace:
        target = previous
        try:
            os.link(previous, backup)
        except OSError:
            shutil.copy2(previous, backup)
        staged.replace(target)
    else:
        # Do not overwrite a different track with the same title, a shared
        # file, or a file retained from an older format.
        target = folder / staged.name
        suffix = 0
        while True:
            try:
                with target.open("xb"):
                    pass
                break
            except FileExistsError:
                suffix += 1
                target = folder / f"{staged.stem} ({suffix}){ext}"
        try:
            staged.replace(target)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    try:
        metadata["file_path"] = str(target)
        metadata["file_size_bytes"] = target.stat().st_size
        yield
    except BaseException:
        if replace:
            backup.replace(target)
        else:
            target.unlink(missing_ok=True)
        raise
