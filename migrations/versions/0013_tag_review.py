"""Persist lightweight review suggestions without changing tag facts."""

from alembic import op

revision = "0013_tag_review"
down_revision = "0012_collections"


def upgrade():
    op.execute(
        "CREATE TABLE tag_review_feedback(feedback_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES assets(asset_id), kind TEXT NOT NULL, message TEXT NOT NULL, profiles_json TEXT NOT NULL, state TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL, retracted_at TEXT)"
    )
    op.execute("CREATE INDEX tag_review_feedback_asset ON tag_review_feedback(asset_id,created_at)")


def downgrade():
    raise RuntimeError("Restore a verified backup")
