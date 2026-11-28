"""Persistent catalog selection inputs and atomic immutable snapshots."""

from alembic import op

revision = "0022_fixed_selections"
down_revision = "0021_asset_organization"


def upgrade():
    op.execute("""CREATE TABLE asset_selections(
      selection_id TEXT PRIMARY KEY,input_json TEXT NOT NULL,input_checksum TEXT NOT NULL,
      job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id),revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
      cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),created_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE asset_selection_snapshots(
      selection_id TEXT PRIMARY KEY REFERENCES asset_selections(selection_id),data_json TEXT NOT NULL,
      checksum TEXT NOT NULL,item_count INTEGER NOT NULL CHECK(item_count>0 AND item_count<=10000),
      ready_at REAL NOT NULL,expires_at REAL NOT NULL)""")
    op.execute(
        "CREATE TRIGGER immutable_selection_input BEFORE UPDATE OF selection_id,input_json,input_checksum,job_id,created_at ON asset_selections BEGIN SELECT RAISE(ABORT,'immutable selection input'); END"
    )
    op.execute(
        "CREATE TRIGGER keep_selection_input BEFORE DELETE ON asset_selections BEGIN SELECT RAISE(ABORT,'preserve selection input'); END"
    )
    op.execute(
        "CREATE TRIGGER immutable_selection_snapshot BEFORE UPDATE ON asset_selection_snapshots BEGIN SELECT RAISE(ABORT,'immutable selection snapshot'); END"
    )
    op.execute(
        "CREATE TRIGGER keep_selection_snapshot BEFORE DELETE ON asset_selection_snapshots BEGIN SELECT RAISE(ABORT,'preserve selection snapshot'); END"
    )


def downgrade():
    raise RuntimeError("Restore a matching backup; fixed selections must not be erased")
