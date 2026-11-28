"""Use the evaluation report registry name required by the shared contract.

Rename preserves any B reports written before this compatibility correction.
"""

from alembic import op

revision = "0005_evaluation_reports"
down_revision = "0004_annotation_workbench"


def upgrade():
    op.execute("ALTER TABLE annotation_reports RENAME TO evaluation_reports")


def downgrade():
    raise RuntimeError("Restore a matching backup; report history is retained")
