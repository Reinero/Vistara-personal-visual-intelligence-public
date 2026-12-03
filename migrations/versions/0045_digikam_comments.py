"""Retain source descriptions alongside imported digiKam image identities."""

from alembic import op

revision = "0045_digikam_comments"
down_revision = "0044_digikam_ratings"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE digikam_import_comments (
        library_id TEXT, image_id INTEGER, comment_id INTEGER,
        kind INTEGER NOT NULL CHECK (kind BETWEEN 1 AND 3), language TEXT,
        author TEXT, comment_date TEXT, body TEXT NOT NULL,
        PRIMARY KEY(library_id,image_id,comment_id),
        FOREIGN KEY(library_id,image_id) REFERENCES digikam_import_assets(library_id,image_id) ON DELETE CASCADE
    ) WITHOUT ROWID""")


def downgrade():
    op.execute("DROP TABLE digikam_import_comments")
