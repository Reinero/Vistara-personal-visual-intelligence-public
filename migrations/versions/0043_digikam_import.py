"""Persist read-only digiKam bindings and searchable imported tags."""

from alembic import op

revision = "0043_digikam_import"
down_revision = "0042_sidebar_visibility"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE digikam_import_sources (
        library_id TEXT PRIMARY KEY REFERENCES libraries(library_id) ON DELETE CASCADE,
        database_path TEXT NOT NULL, root_id INTEGER NOT NULL, root_key TEXT NOT NULL,
        previous_catalog TEXT NOT NULL
    )""")
    op.execute("""CREATE TABLE digikam_import_assets (
        library_id TEXT REFERENCES digikam_import_sources(library_id) ON DELETE CASCADE,
        image_id INTEGER, file_id TEXT NOT NULL REFERENCES asset_files(file_id) ON DELETE CASCADE,
        asset_id TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
        PRIMARY KEY(library_id,image_id)
    ) WITHOUT ROWID""")
    op.execute("""CREATE TABLE digikam_import_tags (
        library_id TEXT, image_id INTEGER, tag_key TEXT, label TEXT NOT NULL,
        PRIMARY KEY(library_id,image_id,tag_key),
        FOREIGN KEY(library_id,image_id) REFERENCES digikam_import_assets(library_id,image_id) ON DELETE CASCADE
    ) WITHOUT ROWID""")
    op.execute("CREATE INDEX ix_digikam_import_tags_key ON digikam_import_tags(tag_key,library_id,image_id)")
    op.execute("CREATE INDEX ix_digikam_import_tags_label ON digikam_import_tags(label,library_id,image_id)")
    op.execute("CREATE INDEX ix_digikam_import_assets_asset ON digikam_import_assets(asset_id)")


def downgrade():
    op.execute("DROP TABLE digikam_import_tags")
    op.execute("DROP TABLE digikam_import_assets")
    op.execute("DROP TABLE digikam_import_sources")
