"""Store per-library user aliases independently of the published taxonomy."""

from alembic import op

revision = "0027_user_tag_aliases"
down_revision = "0026_device_fallback"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("INSERT INTO revisions(name,value) VALUES ('tag_aliases',0)")
    op.execute("""CREATE TABLE tag_user_aliases (
        alias_id TEXT PRIMARY KEY NOT NULL,
        alias TEXT NOT NULL CHECK(length(alias) BETWEEN 1 AND 512),
        concept_id TEXT NOT NULL REFERENCES tag_concepts(concept_id),
        created_revision INTEGER NOT NULL UNIQUE CHECK(created_revision > 0),
        retracted_revision INTEGER UNIQUE CHECK(retracted_revision > created_revision),
        created_at TEXT NOT NULL,
        retracted_at TEXT,
        CHECK((retracted_revision IS NULL) = (retracted_at IS NULL))
    )""")
    op.execute(
        "CREATE UNIQUE INDEX ix_tag_active_user_alias ON tag_user_aliases(alias) WHERE retracted_revision IS NULL"
    )


def downgrade():
    raise RuntimeError("Restore a pre-upgrade backup to remove user aliases")
