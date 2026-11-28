"""Retrieval plan and permanent reservation foundation; TEST collection stays closed."""

from alembic import op

revision = "0006_retrieval_plans"
down_revision = "0005_evaluation_reports"


def upgrade():
    op.execute("""CREATE TABLE retrieval_batches (
        batch_id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL, checksum TEXT NOT NULL,
        asset_count INTEGER NOT NULL CHECK(asset_count > 0),
        query_count INTEGER NOT NULL CHECK(query_count > 0), created_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE retrieval_plans (
        plan_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES retrieval_batches(batch_id),
        state TEXT NOT NULL CHECK(state IN ('DRAFT','LOCKED')),
        revision INTEGER NOT NULL DEFAULT 1, manifest_json TEXT NOT NULL, checksum TEXT NOT NULL,
        created_at TEXT NOT NULL, locked_at TEXT)""")
    op.execute("""CREATE TABLE retrieval_batch_uses (
        batch_id TEXT PRIMARY KEY REFERENCES retrieval_batches(batch_id),
        plan_id TEXT NOT NULL UNIQUE REFERENCES retrieval_plans(plan_id), created_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE retrieval_material_uses (
        material_key TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES retrieval_plans(plan_id),
        created_at TEXT NOT NULL)""")


def downgrade():
    raise RuntimeError("Restore a matching backup; sealed reservations cannot be released")
