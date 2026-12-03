"""Advance a sidebar revision only when the exact visible asset set changes."""

from alembic import op

revision = "0042_sidebar_visibility"
down_revision = "0041_people_asset_lookup"
branch_labels = None
depends_on = None

VISIBLE = """SELECT a.asset_id FROM assets a JOIN asset_visibility v USING(asset_id)
WHERE v.hidden=0 AND a.retired_at IS NULL AND EXISTS (
 SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
 WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1 AND l.retired_at IS NULL
)"""
EVENTS = (
    ("file_insert", "INSERT ON asset_files", "SELECT new.asset_id", ""),
    ("file_delete", "DELETE ON asset_files", "SELECT old.asset_id", ""),
    ("file_update", "UPDATE OF asset_id,library_id,status ON asset_files",
     "SELECT old.asset_id UNION SELECT new.asset_id",
     "WHEN old.asset_id IS NOT new.asset_id OR old.library_id IS NOT new.library_id OR old.status IS NOT new.status"),
    ("visibility_insert", "INSERT ON asset_visibility", "SELECT new.asset_id", ""),
    ("visibility_delete", "DELETE ON asset_visibility", "SELECT old.asset_id", ""),
    ("visibility_update", "UPDATE OF asset_id,hidden ON asset_visibility",
     "SELECT old.asset_id UNION SELECT new.asset_id", ""),
    ("asset_retire", "UPDATE OF retired_at ON assets", "SELECT new.asset_id",
     "WHEN old.retired_at IS NOT new.retired_at"),
    ("asset_delete", "DELETE ON assets", "SELECT old.asset_id", ""),
    ("library_state", "UPDATE OF enabled,retired_at ON libraries",
     "SELECT asset_id FROM asset_files WHERE library_id=new.library_id",
     "WHEN old.enabled IS NOT new.enabled OR old.retired_at IS NOT new.retired_at"),
)


def upgrade():
    op.execute("CREATE TABLE sidebar_visible_assets(asset_id TEXT PRIMARY KEY) WITHOUT ROWID")
    op.execute("INSERT INTO sidebar_visible_assets " + VISIBLE)
    op.execute("INSERT INTO revisions(name,value) VALUES('sidebar_visible',0)")
    for name, event in (("added", "INSERT"), ("removed", "DELETE")):
        op.execute(f"""CREATE TRIGGER sidebar_member_{name} AFTER {event} ON sidebar_visible_assets
            BEGIN UPDATE revisions SET value=value+1 WHERE name='sidebar_visible'; END""")
    for name, event, affected, guard in EVENTS:
        eligible = f"{VISIBLE} AND a.asset_id IN ({affected})"
        op.execute(f"""CREATE TRIGGER sidebar_{name} AFTER {event} {guard} BEGIN
            DELETE FROM sidebar_visible_assets WHERE asset_id IN ({affected})
              AND asset_id NOT IN ({eligible});
            INSERT INTO sidebar_visible_assets {eligible}
              AND NOT EXISTS(SELECT 1 FROM sidebar_visible_assets m WHERE m.asset_id=a.asset_id);
        END""")


def downgrade():
    for name, *_ in EVENTS:
        op.execute(f"DROP TRIGGER sidebar_{name}")
    op.execute("DROP TABLE sidebar_visible_assets")
    op.execute("DELETE FROM revisions WHERE name='sidebar_visible'")
