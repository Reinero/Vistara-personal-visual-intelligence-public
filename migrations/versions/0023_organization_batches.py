"""One-shot selection usage and durable organization attempts."""

from alembic import op

revision = "0023_organization_batches"
down_revision = "0022_fixed_selections"


def upgrade():
    op.execute("""CREATE TABLE organization_batches(
      batch_id TEXT PRIMARY KEY,selection_id TEXT NOT NULL UNIQUE REFERENCES asset_selections(selection_id),
      command_json TEXT NOT NULL,command_checksum TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
      undo_started INTEGER NOT NULL DEFAULT 0 CHECK(undo_started IN (0,1)),created_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE asset_selection_usage(
      selection_id TEXT PRIMARY KEY REFERENCES asset_selections(selection_id),
      owner TEXT NOT NULL CHECK(owner='assets.organization'),batch_id TEXT NOT NULL UNIQUE REFERENCES organization_batches(batch_id),
      command_checksum TEXT NOT NULL,snapshot_checksum TEXT NOT NULL,
      accepted_selection_revision INTEGER NOT NULL CHECK(accepted_selection_revision>=1),created_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE organization_attempts(
      attempt_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES organization_batches(batch_id),
      ordinal INTEGER NOT NULL CHECK(ordinal>=1),mode TEXT NOT NULL CHECK(mode IN ('APPLY','UNDO')),
      retry_of_attempt_id TEXT REFERENCES organization_attempts(attempt_id),
      job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id),data_json TEXT NOT NULL,checksum TEXT NOT NULL,
      created_at TEXT NOT NULL,UNIQUE(batch_id,ordinal),UNIQUE(attempt_id,batch_id,mode))""")
    op.execute("""CREATE TABLE organization_batch_items(
      attempt_id TEXT NOT NULL,asset_id TEXT NOT NULL REFERENCES assets(asset_id),batch_id TEXT NOT NULL,
      mode TEXT NOT NULL CHECK(mode IN ('APPLY','UNDO')),
      outcome TEXT NOT NULL CHECK(outcome IN ('SUCCESS','NO_CHANGE','SKIPPED','CONFLICT','FAILED')),
      event_id TEXT UNIQUE REFERENCES asset_organization_events(event_id),data_json TEXT NOT NULL,checksum TEXT NOT NULL,
      PRIMARY KEY(attempt_id,asset_id),FOREIGN KEY(attempt_id,batch_id,mode) REFERENCES organization_attempts(attempt_id,batch_id,mode),
      CHECK((outcome='SUCCESS' AND event_id IS NOT NULL) OR (outcome!='SUCCESS' AND event_id IS NULL)))""")
    op.execute(
        "CREATE UNIQUE INDEX one_organization_success ON organization_batch_items(batch_id,asset_id,mode) WHERE outcome IN ('SUCCESS','NO_CHANGE')"
    )
    for table in ("asset_selection_usage", "organization_attempts", "organization_batch_items"):
        op.execute(
            f"CREATE TRIGGER immutable_{table} BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'immutable organization record'); END"
        )
        op.execute(
            f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'preserve organization record'); END"
        )
    op.execute(
        "CREATE TRIGGER immutable_organization_command BEFORE UPDATE OF batch_id,selection_id,command_json,command_checksum,created_at ON organization_batches BEGIN SELECT RAISE(ABORT,'immutable organization command'); END"
    )
    op.execute(
        "CREATE TRIGGER keep_organization_batches BEFORE DELETE ON organization_batches BEGIN SELECT RAISE(ABORT,'preserve organization batch'); END"
    )


def downgrade():
    raise RuntimeError("Restore a matching backup; organization history must not be erased")
