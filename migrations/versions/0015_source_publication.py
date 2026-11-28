"""D2 source-set builds and immutable database chunks; no model execution in migration."""

from alembic import op

revision = "0015_source_publication"
down_revision = "0014_model_sources"


def upgrade():
    op.execute("ALTER TABLE tag_projections ADD COLUMN format_version INTEGER NOT NULL DEFAULT 1")
    op.execute("ALTER TABLE tag_projections ADD COLUMN source_set_id TEXT REFERENCES tag_source_sets")
    op.execute("ALTER TABLE tag_prediction_settings ADD COLUMN source_set_id TEXT REFERENCES tag_source_sets")
    op.execute(
        "UPDATE tag_prediction_settings SET source_set_id=(SELECT source_set_id FROM tag_source_active WHERE singleton=1)"
    )
    op.execute("INSERT OR IGNORE INTO revisions(name,value) VALUES('source_registry',0)")
    op.execute(
        "CREATE TABLE tag_source_builds(build_id TEXT PRIMARY KEY,job_id TEXT NOT NULL REFERENCES jobs,input_json TEXT NOT NULL,checksum TEXT NOT NULL,chunks_json TEXT NOT NULL,state TEXT NOT NULL,projection_id TEXT REFERENCES tag_projections,created_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_source_chunks(chunk_id TEXT PRIMARY KEY,data_json TEXT NOT NULL,checksum TEXT NOT NULL,created_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_source_prediction_groups(group_id TEXT PRIMARY KEY,previous_group_id TEXT REFERENCES tag_source_prediction_groups,data_json TEXT NOT NULL,checksum TEXT NOT NULL,created_at TEXT NOT NULL)"
    )


def downgrade():
    raise RuntimeError("Restore a verified backup")
