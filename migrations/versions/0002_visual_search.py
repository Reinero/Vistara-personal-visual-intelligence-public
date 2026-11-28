"""Versioned embedding cache and immutable exact-search generations."""

from alembic import op

revision = "0002_visual_search"
down_revision = "0001_foundation"


def upgrade():
    op.execute("""CREATE TABLE embeddings (
      asset_id TEXT NOT NULL REFERENCES assets(asset_id),encoder_fingerprint TEXT NOT NULL,
      dimension INTEGER NOT NULL,vector_ref TEXT NOT NULL,checksum TEXT NOT NULL,computed_at TEXT NOT NULL,
      PRIMARY KEY(asset_id,encoder_fingerprint))""")
    op.execute("""CREATE TABLE index_generations (
      generation_id TEXT PRIMARY KEY,encoder_fingerprint TEXT NOT NULL,model_path TEXT NOT NULL,
      manifest_ref TEXT NOT NULL,manifest_checksum TEXT NOT NULL,asset_count INTEGER NOT NULL,
      catalog_revision INTEGER NOT NULL,state TEXT NOT NULL,created_at TEXT NOT NULL)""")
    op.execute(
        "CREATE TABLE active_artifacts (kind TEXT PRIMARY KEY,artifact_id TEXT NOT NULL,revision INTEGER NOT NULL)"
    )
    op.execute("INSERT OR IGNORE INTO revisions(name,value) VALUES('index',0)")


def downgrade():
    raise RuntimeError("Restore a matching backup; do not erase embedding or activation history")
