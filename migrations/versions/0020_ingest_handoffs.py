"""Durable post-ingest tagging intent and owned source-group/publication references."""

from alembic import op

revision = "0020_ingest_handoffs"
down_revision = "0019_scoped_execution"


def upgrade():
    op.execute("""CREATE TABLE ingest_tag_intents(
      intent_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES ingest_batches(batch_id),
      sequence INTEGER NOT NULL,origin TEXT NOT NULL,context_json TEXT NOT NULL,checksum TEXT NOT NULL,
      state TEXT NOT NULL,cancel_requested INTEGER NOT NULL DEFAULT 0,current_handoff_id TEXT,
      created_at TEXT NOT NULL,UNIQUE(batch_id,sequence))""")
    op.execute("""CREATE TABLE ingest_handoffs(
      handoff_id TEXT PRIMARY KEY,intent_id TEXT NOT NULL REFERENCES ingest_tag_intents(intent_id),
      result_id TEXT NOT NULL REFERENCES ingest_results(result_id),pool_json TEXT NOT NULL,checksum TEXT NOT NULL,
      state TEXT NOT NULL,error_code TEXT,group_id TEXT,publication_job_id TEXT,target_watermark INTEGER,
      publication_state TEXT NOT NULL DEFAULT 'NOT_REQUESTED',created_at TEXT NOT NULL,
      UNIQUE(intent_id,result_id))""")
    op.execute("""CREATE TABLE ingest_handoff_groups(
      group_id TEXT PRIMARY KEY REFERENCES tag_source_prediction_groups(group_id),
      handoff_id TEXT NOT NULL REFERENCES ingest_handoffs(handoff_id),created_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE ingest_handoff_publications(
      job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),handoff_id TEXT NOT NULL REFERENCES ingest_handoffs(handoff_id),
      created_at TEXT NOT NULL)""")
    op.execute(
        "CREATE TRIGGER immutable_ingest_intent BEFORE UPDATE OF batch_id,sequence,origin,context_json,checksum ON ingest_tag_intents BEGIN SELECT RAISE(ABORT,'immutable tagging intent'); END"
    )
    op.execute(
        "CREATE TRIGGER immutable_ingest_handoff BEFORE UPDATE OF intent_id,result_id,pool_json,checksum ON ingest_handoffs BEGIN SELECT RAISE(ABORT,'immutable handoff input'); END"
    )
    for table in (
        "ingest_tag_intents",
        "ingest_handoffs",
        "ingest_handoff_groups",
        "ingest_handoff_publications",
    ):
        op.execute(
            f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'preserve handoff history'); END"
        )
    for table in ("ingest_handoff_groups", "ingest_handoff_publications"):
        op.execute(
            f"CREATE TRIGGER immutable_{table} BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'immutable handoff reference'); END"
        )


def downgrade():
    raise RuntimeError("Restore a matching backup; do not erase tagging history")
