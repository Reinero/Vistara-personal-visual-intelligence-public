"""Add shared immutable storage for frozen source input pages."""

from alembic import op

from pvi_core.taxonomy.adapters.source_page_storage import POOL_TRIGGERS

revision = "0036_source_input_page_pool"
down_revision = "0035_source_input_page_codec"


def upgrade():
    op.execute("""CREATE TABLE tag_source_input_blobs(
        digest TEXT PRIMARY KEY CHECK(length(digest)=64),
        data NOT NULL CHECK(typeof(data) IN ('blob','text') AND length(CAST(data AS BLOB))<=1048576)
    ) WITHOUT ROWID""")
    op.execute("ALTER TABLE tag_source_input_pages ADD COLUMN blob_digest TEXT REFERENCES tag_source_input_blobs(digest)")
    op.execute("CREATE INDEX tag_source_input_page_digest ON tag_source_input_pages(blob_digest) WHERE blob_digest IS NOT NULL")
    for statement in POOL_TRIGGERS.values():
        op.execute(statement)


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup")
