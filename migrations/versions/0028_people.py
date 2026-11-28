"""Scanned illustration observations and reversible appearance groups."""

from alembic import op

revision = "0028_people"
down_revision = "0027_user_tag_aliases"
branch_labels = depends_on = None


def upgrade():
    op.execute("CREATE TABLE people_imports(batch_id TEXT PRIMARY KEY REFERENCES ingest_batches(batch_id))")
    op.execute(
        "CREATE TABLE people_scans(asset_id TEXT PRIMARY KEY REFERENCES assets(asset_id), job_id TEXT NOT NULL)"
    )
    op.execute("""CREATE TABLE people_faces(position INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
        asset_id TEXT NOT NULL REFERENCES people_scans(asset_id), box TEXT NOT NULL,
        portrait BLOB NOT NULL, feature BLOB NOT NULL)""")
    op.execute("""CREATE TABLE people_index(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        revision INTEGER NOT NULL, distances BLOB NOT NULL, tree TEXT NOT NULL, density TEXT NOT NULL)""")
    op.execute("INSERT INTO people_index VALUES(1,0,X'','[]','[]')")
    op.execute(
        """CREATE TABLE people_edits(rev INTEGER PRIMARY KEY, state TEXT NOT NULL, previous INTEGER NOT NULL)"""
    )


def downgrade():
    raise RuntimeError("Restore a pre-upgrade backup to remove people observations")
