"""M2-A immutable model outputs and unreviewed legacy observations."""

from alembic import op

revision = "0010_auto_tags"
down_revision = "0009_sealed_execution"


def upgrade():
    op.execute(
        "CREATE TABLE tagger_manifests (fingerprint TEXT PRIMARY KEY, tagger_id TEXT NOT NULL, revision TEXT NOT NULL, manifest_json TEXT NOT NULL, checksum TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(tagger_id,revision))"
    )
    op.execute(
        "CREATE TABLE tag_vocabularies (version TEXT PRIMARY KEY, data_json TEXT NOT NULL, checksum TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    op.execute(
        "CREATE TABLE tag_prediction_profiles (profile_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL REFERENCES tagger_manifests, vocabulary_version TEXT NOT NULL REFERENCES tag_vocabularies, policy_json TEXT NOT NULL, checksum TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    for name in ("tag_prediction_runs", "tag_import_runs"):
        op.execute(
            f"CREATE TABLE {name} (run_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs, profile_id TEXT REFERENCES tag_prediction_profiles, manifest_json TEXT NOT NULL, checksum TEXT NOT NULL, input_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)"
        )
    op.execute(
        "CREATE TABLE tag_prediction_artifacts (prediction_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES assets, asset_sha256 TEXT NOT NULL, fingerprint TEXT NOT NULL REFERENCES tagger_manifests, output_ref TEXT NOT NULL, checksum TEXT NOT NULL, label_manifest_hash TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(asset_sha256,fingerprint))"
    )
    op.execute(
        "CREATE TABLE tag_prediction_assignments (profile_id TEXT NOT NULL REFERENCES tag_prediction_profiles, asset_id TEXT NOT NULL REFERENCES assets, prediction_id TEXT REFERENCES tag_prediction_artifacts, state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','READY','FAILED','UNSUPPORTED','STALE')), reason_code TEXT, revision INTEGER NOT NULL, PRIMARY KEY(profile_id,asset_id))"
    )
    op.execute(
        "CREATE TABLE tag_legacy_batches (batch_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES assets, asset_sha256 TEXT NOT NULL, payload_hash TEXT NOT NULL, payload_json TEXT NOT NULL, importer_version TEXT NOT NULL, previous_batch_id TEXT REFERENCES tag_legacy_batches, created_at TEXT NOT NULL, UNIQUE(asset_sha256,payload_hash,importer_version))"
    )
    op.execute(
        "CREATE TABLE tag_raw_observations (observation_id TEXT PRIMARY KEY, asset_id TEXT NOT NULL REFERENCES assets, import_batch_id TEXT REFERENCES tag_legacy_batches, prediction_id TEXT REFERENCES tag_prediction_artifacts, label_id TEXT, score REAL, model_fingerprint TEXT, raw_tag TEXT NOT NULL, raw_category TEXT NOT NULL, origin_kind TEXT NOT NULL CHECK(origin_kind IN ('USER_IMPORT','MODEL')), review_status TEXT NOT NULL CHECK(review_status='UNREVIEWED'), source_unknown INTEGER NOT NULL, observed_at TEXT NOT NULL, UNIQUE(import_batch_id,raw_tag), UNIQUE(prediction_id,label_id), CHECK((origin_kind='USER_IMPORT' AND import_batch_id IS NOT NULL AND prediction_id IS NULL) OR (origin_kind='MODEL' AND import_batch_id IS NULL AND prediction_id IS NOT NULL AND label_id IS NOT NULL AND score IS NOT NULL AND score BETWEEN 0 AND 1 AND model_fingerprint IS NOT NULL)))"
    )
    op.execute(
        "CREATE INDEX tag_observations_asset ON tag_raw_observations(asset_id,observed_at,observation_id)"
    )
    op.execute("CREATE INDEX tag_legacy_asset ON tag_legacy_batches(asset_id)")
    op.execute("INSERT OR IGNORE INTO revisions(name,value) VALUES('prediction',0)")


def downgrade():
    raise RuntimeError("Restore a verified backup")
