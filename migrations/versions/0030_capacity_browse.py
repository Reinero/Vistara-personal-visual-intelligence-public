"""Cover the import-order gallery query with narrow indexes."""

from alembic import op

revision = "0030_capacity_browse"
down_revision = "0029_collection_lifecycle"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE INDEX assets_import_order ON assets(created_at,asset_id)")
    op.execute("CREATE INDEX asset_visibility_lookup ON asset_visibility(asset_id,hidden)")
    op.execute(
        "CREATE INDEX asset_files_available_library ON asset_files(asset_id,library_id) "
        "WHERE status='AVAILABLE'"
    )


def downgrade():
    op.execute("DROP INDEX asset_files_available_library")
    op.execute("DROP INDEX asset_visibility_lookup")
    op.execute("DROP INDEX assets_import_order")
