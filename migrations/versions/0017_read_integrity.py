"""Invalidate validated immutable projection reads on any mutation of their dependencies."""

from alembic import op

revision = "0017_read_integrity"
down_revision = "0016_source_corrections"


def upgrade():
    op.execute(
        "CREATE TABLE tag_read_integrity(singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL)"
    )
    op.execute("INSERT INTO tag_read_integrity VALUES(1,0)")
    # Inserts cannot alter an existing immutable ID. Pointer changes select a different generation.
    # UPDATE/DELETE triggers also see direct SQL / external connections, unlike an in-memory epoch.
    for table in (
        "tag_source_chunks",
        "tag_raw_observations",
        "tag_projections",
        "tag_prediction_profiles",
        "tag_vocabularies",
        "tag_source_sets",
        "tag_profile_source_links",
        "tag_model_sources",
        "tagger_manifests",
    ):
        for operation in ("UPDATE", "DELETE"):
            name = f"read_integrity_{table}_{operation.lower()}"
            op.execute(
                f"CREATE TRIGGER {name} AFTER {operation} ON {table} BEGIN UPDATE tag_read_integrity SET revision=revision+1 WHERE singleton=1; END"
            )


def downgrade():
    raise RuntimeError("Restore a verified backup")
