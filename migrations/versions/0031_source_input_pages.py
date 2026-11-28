"""Store source publication inputs in versioned, checksum-bound pages."""

from alembic import op

revision = "0031_source_input_pages"
down_revision = "0030_capacity_browse"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "CREATE TABLE tag_source_input_pages("
        "build_id TEXT NOT NULL REFERENCES tag_source_builds(build_id) ON DELETE CASCADE,"
        "ordinal INTEGER NOT NULL CHECK(ordinal>=0),"
        "data_json TEXT NOT NULL CHECK(length(CAST(data_json AS BLOB))<=1048576),"
        "PRIMARY KEY(build_id,ordinal)) WITHOUT ROWID"
    )


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup")
