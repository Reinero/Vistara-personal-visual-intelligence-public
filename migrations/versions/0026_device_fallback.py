"""Persist execution state and exact successful prediction references per run."""

from alembic import op

revision = "0026_device_fallback"
down_revision = "0025_execution_recipes"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE tag_run_device_state (
        run_id TEXT PRIMARY KEY NOT NULL REFERENCES tag_prediction_runs(run_id),
        fingerprint TEXT NOT NULL REFERENCES tagger_manifests(fingerprint),
        active_recipe_id TEXT NOT NULL,
        fallback_reason TEXT,
        fallback_asset_id TEXT REFERENCES assets(asset_id),
        FOREIGN KEY(active_recipe_id, fingerprint) REFERENCES tag_execution_recipes(execution_recipe_id, fingerprint),
        CHECK(fallback_asset_id IS NULL OR fallback_reason IS NOT NULL)
    )""")
    op.execute("""CREATE TABLE tag_run_prediction_refs (
        run_id TEXT NOT NULL REFERENCES tag_run_device_state(run_id),
        asset_id TEXT NOT NULL REFERENCES assets(asset_id),
        prediction_id TEXT NOT NULL REFERENCES tag_prediction_artifacts(prediction_id),
        PRIMARY KEY(run_id, asset_id)
    )""")
    op.execute("CREATE INDEX ix_run_prediction_ref ON tag_run_prediction_refs(prediction_id)")


def downgrade():
    raise RuntimeError("Restore a pre-upgrade backup to return to the legacy prediction schema")
