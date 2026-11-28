"""M2-B immutable taxonomy facts and atomic published projections."""

from alembic import op

revision = "0011_tag_projections"
down_revision = "0010_auto_tags"


def upgrade():
    op.execute(
        "CREATE TABLE tag_concepts(concept_id TEXT PRIMARY KEY,slug TEXT NOT NULL UNIQUE,display_name TEXT NOT NULL,type TEXT NOT NULL,aliases_json TEXT NOT NULL,created_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_correction_events(event_id TEXT PRIMARY KEY,asset_id TEXT NOT NULL REFERENCES assets,target_key TEXT NOT NULL,action TEXT NOT NULL,lane TEXT NOT NULL,target_event_id TEXT REFERENCES tag_correction_events,revision INTEGER NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(asset_id,target_key,revision))"
    )
    op.execute("CREATE INDEX tag_correction_target ON tag_correction_events(asset_id,target_key,revision)")
    op.execute(
        "CREATE TABLE tag_projections(projection_id TEXT PRIMARY KEY,profile_id TEXT REFERENCES tag_prediction_profiles,taxonomy_revision INTEGER NOT NULL,prediction_revision INTEGER NOT NULL,data_json TEXT NOT NULL,checksum TEXT NOT NULL,created_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_projection_builds(build_id TEXT PRIMARY KEY,job_id TEXT REFERENCES jobs,input_json TEXT NOT NULL,checksum TEXT NOT NULL,projection_id TEXT REFERENCES tag_projections,created_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_active(singleton INTEGER PRIMARY KEY CHECK(singleton=1),profile_id TEXT REFERENCES tag_prediction_profiles,projection_id TEXT REFERENCES tag_projections,activation_revision INTEGER NOT NULL)"
    )
    op.execute("INSERT INTO tag_active VALUES(1,NULL,NULL,0)")
    op.execute(
        "CREATE TABLE tag_prediction_settings(singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,profile_id TEXT REFERENCES tag_prediction_profiles,scope_json TEXT NOT NULL,auto_process_new INTEGER NOT NULL,baseline_json TEXT NOT NULL)"
    )
    op.get_bind().exec_driver_sql(
        "INSERT INTO tag_prediction_settings VALUES(1,0,NULL,?,0,'[]')", ('{"mode":"ALL_ENABLED","ids":[]}',)
    )


def downgrade():
    raise RuntimeError("Restore a verified backup")
