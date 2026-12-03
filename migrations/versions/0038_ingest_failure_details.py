import sqlalchemy as sa
from alembic import op

revision = "0038_ingest_failure_details"
down_revision = "0037_source_build_checkpoints"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("job_items", sa.Column("details_json", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("job_items", "details_json")
