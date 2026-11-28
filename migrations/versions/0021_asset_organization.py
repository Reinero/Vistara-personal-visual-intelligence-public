"""Asset-scoped favorite/note events, independent of taxonomy and preferences."""

from alembic import op

revision = "0021_asset_organization"
down_revision = "0020_ingest_handoffs"


def upgrade():
    op.execute("""CREATE TABLE asset_organization_events(
      event_id TEXT PRIMARY KEY,asset_id TEXT NOT NULL REFERENCES assets(asset_id),
      revision INTEGER NOT NULL CHECK(revision>0),previous_event_id TEXT REFERENCES asset_organization_events(event_id),
      data_json TEXT NOT NULL,checksum TEXT NOT NULL,UNIQUE(asset_id,revision))""")
    op.execute(
        "CREATE TRIGGER immutable_asset_organization BEFORE UPDATE ON asset_organization_events BEGIN SELECT RAISE(ABORT,'immutable organization event'); END"
    )
    op.execute(
        "CREATE TRIGGER keep_asset_organization BEFORE DELETE ON asset_organization_events BEGIN SELECT RAISE(ABORT,'preserve organization history'); END"
    )
    op.execute("INSERT INTO revisions(name,value) VALUES('asset_user',0)")


def downgrade():
    raise RuntimeError("Restore a matching backup; do not erase user facts")
