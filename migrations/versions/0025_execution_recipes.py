"""Partition complete prediction outputs by an optional execution recipe."""

from alembic import op

revision = "0025_execution_recipes"
down_revision = "0024_manual_albums"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    # Rebuilding a referenced SQLite table requires FK enforcement to be
    # suspended before the outer transaction. Initialization checks closure.
    if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one():
        raise RuntimeError("Execution recipe migration requires the PVI maintenance entry point")
    op.execute("""CREATE TABLE tag_execution_recipes (
        execution_recipe_id TEXT PRIMARY KEY NOT NULL,
        fingerprint TEXT NOT NULL REFERENCES tagger_manifests(fingerprint),
        recipe_json TEXT NOT NULL,
        UNIQUE(execution_recipe_id, fingerprint)
    )""")
    op.execute("""CREATE TABLE tag_prediction_artifacts_new (
        prediction_id TEXT PRIMARY KEY,
        asset_id TEXT NOT NULL REFERENCES assets,
        asset_sha256 TEXT NOT NULL,
        fingerprint TEXT NOT NULL REFERENCES tagger_manifests,
        output_ref TEXT NOT NULL,
        checksum TEXT NOT NULL,
        label_manifest_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        execution_recipe_id TEXT,
        FOREIGN KEY(execution_recipe_id, fingerprint)
            REFERENCES tag_execution_recipes(execution_recipe_id, fingerprint)
    )""")
    op.execute("""INSERT INTO tag_prediction_artifacts_new (
        prediction_id, asset_id, asset_sha256, fingerprint, output_ref, checksum, label_manifest_hash, created_at
    ) SELECT prediction_id, asset_id, asset_sha256, fingerprint, output_ref, checksum, label_manifest_hash, created_at
      FROM tag_prediction_artifacts""")
    op.execute("DROP TABLE tag_prediction_artifacts")
    op.execute("ALTER TABLE tag_prediction_artifacts_new RENAME TO tag_prediction_artifacts")
    op.execute("""CREATE UNIQUE INDEX uq_legacy_prediction ON tag_prediction_artifacts(asset_sha256, fingerprint)
        WHERE execution_recipe_id IS NULL""")
    op.execute("""CREATE UNIQUE INDEX uq_recipe_prediction ON tag_prediction_artifacts(asset_sha256, fingerprint, execution_recipe_id)
        WHERE execution_recipe_id IS NOT NULL""")


def downgrade():
    raise RuntimeError("Restore a pre-upgrade backup to return to the legacy prediction schema")
