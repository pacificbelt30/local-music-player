from datetime import datetime
from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.database import Base


class YouTubeOAuthToken(Base):
    __tablename__ = "youtube_oauth_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token: Mapped[str] = mapped_column(Text, nullable=False)
    token_expiry: Mapped[datetime | None] = mapped_column(DateTime)
    scope: Mapped[str | None] = mapped_column(Text)
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime)
    refresh_token_expiry: Mapped[datetime | None] = mapped_column(DateTime)
    last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime)
    refresh_error: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class YoutubePlaylistSync(Base):
    __tablename__ = "youtube_playlist_syncs"
    # The same playlist can be synced once per format (e.g. mp3 + mp4)
    __table_args__ = (UniqueConstraint("playlist_id", "audio_format", name="uq_playlist_syncs_playlist_id_format"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    playlist_id: Mapped[str] = mapped_column(String(64), nullable=False)
    playlist_name: Mapped[str] = mapped_column(Text, nullable=False)
    audio_format: Mapped[str] = mapped_column(String(10), default="mp3")  # audio: mp3/flac/aac/ogg/m4a, video: mp4/webm
    audio_quality: Mapped[str] = mapped_column(String(10), default="192")
    # Download directory name, fixed at sync creation so files never split
    # across folders when another sync with the same playlist name is added later
    dir_name: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    source_type: Mapped[str] = mapped_column(String(8), default="api")  # "api" | "url"
    source_url: Mapped[str] = mapped_column(String(2048), default="")
    profile_id: Mapped[int | None] = mapped_column(Integer)
    profile_name: Mapped[str | None] = mapped_column(String(80))
    target_folder_id: Mapped[str | None] = mapped_column(String(128))
    target_device_id: Mapped[str | None] = mapped_column(String(128))
    target_scope: Mapped[str] = mapped_column(String(16), default="downloads")
    last_synced: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    tracks: Mapped[list["PlaylistSyncTrack"]] = relationship(back_populates="playlist_sync", cascade="all, delete-orphan")


class PlaylistSyncTrack(Base):
    __tablename__ = "playlist_sync_tracks"
    __table_args__ = (
        UniqueConstraint("playlist_sync_id", "youtube_id"),
        Index("ix_sync_tracks_position", "playlist_sync_id", "position", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    playlist_sync_id: Mapped[int] = mapped_column(Integer, ForeignKey("youtube_playlist_syncs.id", ondelete="CASCADE"), nullable=False)
    youtube_id: Mapped[str] = mapped_column(String(20), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    artist: Mapped[str | None] = mapped_column(Text)
    duration_secs: Mapped[int | None] = mapped_column(Integer)
    position: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending/downloading/complete/failed/removed
    file_path: Mapped[str | None] = mapped_column(Text)
    file_format: Mapped[str | None] = mapped_column(String(10))
    # Null on pre-existing files. Targets and measured averages are different.
    file_quality: Mapped[str | None] = mapped_column(String(10))
    file_bitrate_kbps: Mapped[int | None] = mapped_column(Integer)
    fallback_from: Mapped[str | None] = mapped_column(String(10))
    file_size_bytes: Mapped[int | None] = mapped_column(Integer)
    thumbnail_path: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    downloaded_at: Mapped[datetime | None] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    celery_task_id: Mapped[str | None] = mapped_column(String(64))
    # A one-time replacement keeps the selected options across worker restarts/retries.
    audio_request: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))

    removed_at: Mapped[datetime | None] = mapped_column(DateTime)
    keep_local: Mapped[bool] = mapped_column(Boolean, default=False)
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)

    playlist_sync: Mapped["YoutubePlaylistSync"] = relationship(back_populates="tracks")


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class UrlSource(Base):
    __tablename__ = "url_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    url: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    # Dedupe key from normalize_youtube_url() — catches youtu.be/youtube.com,
    # www/m/music subdomains, tracking params, etc. that "url" (exact match)
    # treats as different URLs even though they point at the same resource.
    canonical_url: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    url_type: Mapped[str] = mapped_column(String(20), nullable=False)  # video/playlist/channel
    audio_format: Mapped[str] = mapped_column(String(10), default="mp3")  # audio: mp3/flac/aac/ogg/m4a, video: mp4/webm
    audio_quality: Mapped[str] = mapped_column(String(10), default="192")
    title: Mapped[str | None] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    profile_id: Mapped[int | None] = mapped_column(Integer)
    profile_name: Mapped[str | None] = mapped_column(String(80))
    target_folder_id: Mapped[str | None] = mapped_column(String(128))
    target_device_id: Mapped[str | None] = mapped_column(String(128))
    target_scope: Mapped[str] = mapped_column(String(16), default="downloads")
    last_synced: Mapped[datetime | None] = mapped_column(DateTime)
    sync_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    jobs: Mapped[list["DownloadJob"]] = relationship(back_populates="url_source", cascade="all, delete-orphan")
    playlist_tracks: Mapped[list["PlaylistTrack"]] = relationship(back_populates="url_source", cascade="all, delete-orphan")


class DownloadJob(Base):
    __tablename__ = "download_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    url_source_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("url_sources.id", ondelete="CASCADE"))
    youtube_id: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending/downloading/complete/failed/skipped
    progress_pct: Mapped[float] = mapped_column(Float, default=0.0)
    celery_task_id: Mapped[str | None] = mapped_column(String(64))
    # A one-time replacement keeps the selected options across worker restarts/retries.
    audio_request: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    url_source: Mapped["UrlSource | None"] = relationship(back_populates="jobs")


class Track(Base):
    __tablename__ = "tracks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    youtube_id: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    artist: Mapped[str | None] = mapped_column(Text)
    album: Mapped[str | None] = mapped_column(Text)
    duration_secs: Mapped[int | None] = mapped_column(Integer)
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    file_format: Mapped[str | None] = mapped_column(String(10))
    # Null on pre-existing files. Targets and measured averages are different.
    file_quality: Mapped[str | None] = mapped_column(String(10))
    file_bitrate_kbps: Mapped[int | None] = mapped_column(Integer)
    fallback_from: Mapped[str | None] = mapped_column(String(10))
    file_size_bytes: Mapped[int | None] = mapped_column(Integer)
    thumbnail_path: Mapped[str | None] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_played_at: Mapped[datetime | None] = mapped_column(DateTime)
    play_count: Mapped[int] = mapped_column(Integer, default=0)

    playlist_tracks: Mapped[list["PlaylistTrack"]] = relationship(back_populates="track", cascade="all, delete-orphan")


class PlaylistTrack(Base):
    __tablename__ = "playlist_tracks"
    __table_args__ = (UniqueConstraint("url_source_id", "track_id"),)

    url_source_id: Mapped[int] = mapped_column(Integer, ForeignKey("url_sources.id", ondelete="CASCADE"), primary_key=True)
    track_id: Mapped[int] = mapped_column(Integer, ForeignKey("tracks.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int | None] = mapped_column(Integer)

    url_source: Mapped["UrlSource"] = relationship(back_populates="playlist_tracks")
    track: Mapped["Track"] = relationship(back_populates="playlist_tracks")


class MediaProfile(Base):
    __tablename__ = "media_profiles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    audio_format: Mapped[str] = mapped_column(String(10), nullable=False)
    audio_quality: Mapped[str] = mapped_column(String(10), nullable=False)
    target_folder_id: Mapped[str | None] = mapped_column(String(128))
    target_device_id: Mapped[str | None] = mapped_column(String(128))
    target_scope: Mapped[str] = mapped_column(String(16), default="downloads")


class SyncEvent(Base):
    __tablename__ = "sync_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sync_id: Mapped[int] = mapped_column(Integer, ForeignKey("youtube_playlist_syncs.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    details: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
