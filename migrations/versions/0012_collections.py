"""Versioned dynamic album definitions; never store image membership."""

from alembic import op

revision = "0012_collections"
down_revision = "0011_tag_projections"


def upgrade():
    op.execute(
        "CREATE TABLE albums(album_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL, definition_json TEXT NOT NULL, checksum TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE album_revisions(album_id TEXT NOT NULL REFERENCES albums, revision INTEGER NOT NULL, state TEXT NOT NULL, definition_json TEXT NOT NULL, checksum TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(album_id,revision))"
    )


def downgrade():
    raise RuntimeError("Restore a verified backup")
