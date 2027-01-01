"""Track verified audio outputs and one-time redownload requests."""

import sqlalchemy as sa
from alembic import op

revision = "4be2f3a4b5c6"
down_revision = "3ad1e2f3a4b5"
branch_labels = None
depends_on = None


def upgrade():
    # Leave old files unknown: a sync's current preference may differ from its files.
    for table in ("tracks", "playlist_sync_tracks"):
        op.add_column(table, sa.Column("file_quality", sa.String(10)))
        op.add_column(table, sa.Column("file_bitrate_kbps", sa.Integer()))
        op.add_column(table, sa.Column("fallback_from", sa.String(10)))
    for table in ("download_jobs", "playlist_sync_tracks"):
        op.add_column(table, sa.Column("audio_request", sa.JSON(none_as_null=True)))


def downgrade():
    for table in ("download_jobs", "playlist_sync_tracks"):
        op.drop_column(table, "audio_request")
    for table in ("tracks", "playlist_sync_tracks"):
        op.drop_column(table, "file_quality")
        op.drop_column(table, "file_bitrate_kbps")
        op.drop_column(table, "fallback_from")
