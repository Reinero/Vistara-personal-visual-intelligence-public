"""Durable scope preparations; immutable manifests survive process restart."""

from alembic import op

revision = "0018_scoped_preparations"
down_revision = "0017_read_integrity"


def upgrade():
    op.execute("""CREATE TABLE ingest_preparations(
      preparation_id TEXT PRIMARY KEY, library_id TEXT NOT NULL REFERENCES libraries(library_id),
      library_revision INTEGER NOT NULL, root_identity TEXT NOT NULL,
      selection_json TEXT NOT NULL, limits_json TEXT NOT NULL,
      job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id), revision INTEGER NOT NULL DEFAULT 1,
      manifest_ref TEXT, manifest_hash TEXT, ready_at REAL, expires_at REAL,
      accepted_batch_id TEXT UNIQUE, created_at TEXT NOT NULL,
      CHECK((manifest_ref IS NULL) = (manifest_hash IS NULL)))""")
    op.execute("""CREATE TABLE ingest_batches(
      batch_id TEXT PRIMARY KEY, preparation_id TEXT NOT NULL UNIQUE REFERENCES ingest_preparations(preparation_id),
      input_manifest_ref TEXT NOT NULL, input_manifest_hash TEXT NOT NULL,
      mode TEXT NOT NULL CHECK(mode='IMPORT_ONLY'), state TEXT NOT NULL DEFAULT 'QUEUED',
      revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)""")
    op.execute("""CREATE TRIGGER ingest_input_immutable BEFORE UPDATE OF
      library_id,library_revision,root_identity,selection_json,limits_json ON ingest_preparations
      BEGIN SELECT RAISE(ABORT,'immutable scope input'); END""")
    op.execute("""CREATE TRIGGER ingest_manifest_immutable BEFORE UPDATE OF manifest_ref,manifest_hash
      ON ingest_preparations WHEN OLD.manifest_ref IS NOT NULL
      BEGIN SELECT RAISE(ABORT,'immutable scope manifest'); END""")
    op.execute("""CREATE TRIGGER ingest_batch_immutable BEFORE UPDATE OF preparation_id,
      input_manifest_ref,input_manifest_hash,mode ON ingest_batches
      BEGIN SELECT RAISE(ABORT,'immutable batch input'); END""")


def downgrade():
    raise RuntimeError("Restore a version-matched backup instead of destructive downgrade")
