"""Persist the path-only digiKam baseline alongside each enabled collection."""
from alembic import op

revision = "0040_digikam_catalog"
down_revision = "0039_home_exact_count"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE digikam_collections (
        library_id TEXT PRIMARY KEY REFERENCES libraries(library_id) ON DELETE CASCADE,
        initialized INTEGER NOT NULL DEFAULT 0
    )""")
    op.execute("""CREATE TABLE digikam_catalog_files (
        library_id TEXT NOT NULL REFERENCES digikam_collections(library_id) ON DELETE CASCADE,
        path TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
        unique_hash TEXT, PRIMARY KEY(library_id,path)
    ) WITHOUT ROWID""")


def downgrade():
    op.execute("DROP TABLE digikam_catalog_files")
    op.execute("DROP TABLE digikam_collections")
