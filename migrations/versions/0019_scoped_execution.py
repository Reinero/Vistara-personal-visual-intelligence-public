"""Fixed-manifest import attempts, item ledger and immutable result snapshots."""

from alembic import op

revision = "0019_scoped_execution"
down_revision = "0018_scoped_preparations"


def upgrade():
    op.execute("ALTER TABLE ingest_batches ADD COLUMN current_attempt_id TEXT")
    op.execute("ALTER TABLE ingest_batches ADD COLUMN result_id TEXT")
    op.execute("ALTER TABLE ingest_batches ADD COLUMN error_code TEXT")
    op.execute("UPDATE ingest_batches SET state='FAILED',error_code='EXECUTION_RECORD_MISSING'")
    op.execute("""CREATE TABLE ingest_attempts(
      attempt_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES ingest_batches(batch_id),
      job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id),retry_of TEXT REFERENCES ingest_attempts(attempt_id),
      library_revision INTEGER NOT NULL,decode_limits_json TEXT NOT NULL,created_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE ingest_items(
      batch_id TEXT NOT NULL REFERENCES ingest_batches(batch_id),item_id TEXT NOT NULL,
      attempt_id TEXT NOT NULL REFERENCES ingest_attempts(attempt_id),state TEXT NOT NULL,
      asset_id TEXT REFERENCES assets(asset_id),sha256 TEXT,file_id TEXT REFERENCES asset_files(file_id),
      error_code TEXT,PRIMARY KEY(batch_id,item_id))""")
    op.execute("""CREATE TABLE ingest_item_history(
      attempt_id TEXT NOT NULL REFERENCES ingest_attempts(attempt_id),item_id TEXT NOT NULL,
      state TEXT NOT NULL,asset_id TEXT,sha256 TEXT,file_id TEXT,error_code TEXT,
      PRIMARY KEY(attempt_id,item_id))""")
    op.execute("""CREATE TABLE ingest_results(
      result_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES ingest_batches(batch_id),
      attempt_id TEXT NOT NULL UNIQUE REFERENCES ingest_attempts(attempt_id),data_json TEXT NOT NULL,
      checksum TEXT NOT NULL,created_at TEXT NOT NULL)""")
    for table in ("ingest_results", "ingest_item_history", "ingest_attempts"):
        for operation in ("UPDATE", "DELETE"):
            name = f"immutable_{table}_{operation.lower()}"
            op.execute(
                f"CREATE TRIGGER {name} BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'immutable ingest record'); END"
            )


def downgrade():
    raise RuntimeError("Restore a version-matched backup instead of destructive downgrade")
