"""Separate mutable source checkpoints from frozen input. Historical rows stay readable."""

from alembic import op

revision = "0037_source_build_checkpoints"
down_revision = "0036_source_input_page_pool"


def upgrade():
    op.execute("""CREATE TABLE tag_source_progress(
        build_id TEXT PRIMARY KEY REFERENCES tag_source_builds(build_id) ON DELETE CASCADE,
        count INTEGER NOT NULL CHECK(count>=0), digest TEXT NOT NULL CHECK(length(digest)=64)
    ) WITHOUT ROWID""")
    op.execute("""CREATE TABLE tag_source_progress_parts(
        build_id TEXT NOT NULL REFERENCES tag_source_progress(build_id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL CHECK(ordinal>=0),
        chunk_id TEXT NOT NULL REFERENCES tag_source_chunks(chunk_id),
        PRIMARY KEY(build_id,ordinal)
    ) WITHOUT ROWID""")
    op.execute("CREATE INDEX tag_source_progress_chunk ON tag_source_progress_parts(chunk_id)")


def downgrade():
    from pvi_core.kernel.tag_types import canonical
    from pvi_core.taxonomy.adapters.source_checkpoints import MARK, chunks, validate_layout

    db = op.get_bind().connection.driver_connection
    validate_layout(db)
    for (bid,) in db.execute(
        "SELECT build_id FROM tag_source_builds WHERE chunks_json=?", (MARK,)
    ).fetchall():
        value = canonical(chunks(db, bid, MARK))
        db.execute("UPDATE tag_source_builds SET chunks_json=? WHERE build_id=?", (value, bid))
    op.drop_table("tag_source_progress_parts")
    op.drop_table("tag_source_progress")
