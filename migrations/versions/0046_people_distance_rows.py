"""Keep the legacy matrix as a read-only base and append exact distance rows."""

from alembic import op

revision = "0046_people_distance_rows"
down_revision = "0045_digikam_comments"
branch_labels = depends_on = None


def upgrade():
    op.execute("ALTER TABLE people_index RENAME TO people_distance_base")
    op.execute("""CREATE TABLE people_index(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        revision INTEGER NOT NULL, distances BLOB NOT NULL, tree TEXT NOT NULL, density TEXT NOT NULL)""")
    op.execute("INSERT INTO people_index SELECT singleton,revision,X'',tree,density FROM people_distance_base")
    op.execute("CREATE TABLE people_distance_rows(position INTEGER PRIMARY KEY, distances BLOB NOT NULL)")


def downgrade():
    raise RuntimeError("Restore the pre-upgrade database backup")
