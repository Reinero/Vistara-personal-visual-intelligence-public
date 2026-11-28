"""Reference durable large source inputs without writing them into the database WAL."""

from alembic import op

revision = "0034_source_input_artifact"
down_revision = "0033_source_input_revision"


def upgrade():
    op.execute("ALTER TABLE tag_source_builds ADD COLUMN input_artifact TEXT")


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup")
