"""Look up prediction manifests from the active job queue."""

from alembic import op

revision = "0047_prediction_run_lookup"
down_revision = "0046_people_distance_rows"
branch_labels = depends_on = None


def upgrade():
    op.execute("CREATE INDEX prediction_runs_job_profile ON tag_prediction_runs(job_id,profile_id)")
    # Both page planning and the per-image dispatch guard span legacy and recipe artifacts.
    op.execute("CREATE INDEX prediction_artifacts_asset ON tag_prediction_artifacts(asset_id)")


def downgrade():
    op.execute("DROP INDEX prediction_artifacts_asset")
    op.execute("DROP INDEX prediction_runs_job_profile")
