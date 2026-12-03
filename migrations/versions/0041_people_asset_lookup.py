"""Cover single-asset face lookups in their existing position order."""

from alembic import op

revision = "0041_people_asset_lookup"
down_revision = "0040_digikam_catalog"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_people_faces_asset_position_id", "people_faces", ["asset_id", "position", "id"])


def downgrade():
    op.drop_index("ix_people_faces_asset_position_id", table_name="people_faces")
