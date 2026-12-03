"""Keep digiKam star ratings as source data alongside PVI ratings."""

from alembic import op

revision = "0044_digikam_ratings"
down_revision = "0043_digikam_import"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE digikam_import_ratings (
        library_id TEXT, image_id INTEGER, rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
        PRIMARY KEY(library_id,image_id),
        FOREIGN KEY(library_id,image_id) REFERENCES digikam_import_assets(library_id,image_id) ON DELETE CASCADE
    ) WITHOUT ROWID""")


def downgrade():
    op.execute("DROP TABLE digikam_import_ratings")
