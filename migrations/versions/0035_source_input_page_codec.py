"""Declare support for losslessly compressed inline source input pages."""

revision = "0035_source_input_page_codec"
down_revision = "0034_source_input_artifact"


def upgrade():
    # The existing SQLite column can store both TEXT and BLOB. Keep old pages intact.
    pass


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup")
