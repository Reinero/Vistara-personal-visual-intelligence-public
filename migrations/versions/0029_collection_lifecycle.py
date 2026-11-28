"""Keep historical identities while releasing active roots and content keys."""

from alembic import op

revision = "0029_collection_lifecycle"
down_revision = "0028_people"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    # Referenced table replacement is done only by the existing maintenance
    # migrator, which checks all foreign keys before committing the upgrade.
    if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one():
        raise RuntimeError("Collection lifecycle migration requires PVI maintenance")
    op.execute("ALTER TABLE libraries ADD COLUMN retired_at TEXT")
    op.execute("""CREATE TABLE lifecycle_assets (
        asset_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, format TEXT NOT NULL,
        width INTEGER NOT NULL, height INTEGER NOT NULL, phash TEXT,
        created_at TEXT NOT NULL, thumbnail_ref TEXT, retired_at TEXT)""")
    op.execute("INSERT INTO lifecycle_assets SELECT assets.*, NULL FROM assets")
    op.execute("DROP TABLE assets")
    op.execute("ALTER TABLE lifecycle_assets RENAME TO assets")
    op.execute("CREATE UNIQUE INDEX assets_current_sha ON assets(sha256) WHERE retired_at IS NULL")
    op.execute("DROP INDEX uq_legacy_prediction")
    op.execute("DROP INDEX uq_recipe_prediction")
    op.execute("""CREATE UNIQUE INDEX uq_legacy_prediction
        ON tag_prediction_artifacts(asset_id, fingerprint) WHERE execution_recipe_id IS NULL""")
    op.execute("""CREATE UNIQUE INDEX uq_recipe_prediction
        ON tag_prediction_artifacts(asset_id, fingerprint, execution_recipe_id)
        WHERE execution_recipe_id IS NOT NULL""")
    op.execute("""CREATE TABLE collection_lifecycle(
        operation_id TEXT PRIMARY KEY, action TEXT NOT NULL, library_id TEXT NOT NULL REFERENCES libraries,
        result_json TEXT NOT NULL, created_at TEXT NOT NULL)""")


def downgrade():
    raise RuntimeError("Restore a pre-upgrade backup to return to the previous collection schema")
