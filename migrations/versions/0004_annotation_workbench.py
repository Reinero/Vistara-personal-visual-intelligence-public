"""Evaluation B: immutable partitions, snapshots, fixed rankings and reports."""

from uuid import NAMESPACE_URL, uuid5

from alembic import op
from sqlalchemy import text

revision = "0004_annotation_workbench"
down_revision = "0003_annotations"


def upgrade():
    for sql in [
        "ALTER TABLE annotation_issues ADD COLUMN query_resolution TEXT CHECK(query_resolution IN ('CONFIRM_ORIGINAL','REQUIRES_NEW_VERSION'))",
        """CREATE TABLE annotation_cluster_versions(cluster_version TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES annotation_projects,
        previous_version TEXT REFERENCES annotation_cluster_versions,created_at TEXT NOT NULL)""",
        """CREATE TABLE annotation_cluster_members(cluster_version TEXT NOT NULL REFERENCES annotation_cluster_versions,
        asset_id TEXT NOT NULL REFERENCES assets,group_id TEXT NOT NULL,PRIMARY KEY(cluster_version,asset_id))""",
        """CREATE TABLE annotation_cluster_state(project_id TEXT PRIMARY KEY REFERENCES annotation_projects,
        cluster_version TEXT NOT NULL REFERENCES annotation_cluster_versions,candidate_ready INTEGER NOT NULL DEFAULT 0,
        candidate_version TEXT NOT NULL DEFAULT 'dhash64-distance8-v1',confirmed_revision INTEGER,confirmation_hash TEXT)""",
        """CREATE TABLE annotation_pair_reviews(pair_id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES annotation_projects,
        asset_low TEXT NOT NULL REFERENCES assets,asset_high TEXT NOT NULL REFERENCES assets,distance INTEGER NOT NULL,
        decision TEXT CHECK(decision IN ('SAME','DIFFERENT','UNSURE')),revision INTEGER NOT NULL DEFAULT 0,
        UNIQUE(project_id,asset_low,asset_high),CHECK(asset_low<asset_high))""",
        """CREATE TABLE annotation_snapshots(snapshot_id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES annotation_projects,
        purpose TEXT NOT NULL CHECK(purpose='DEVELOPMENT'),source_revision INTEGER NOT NULL,cluster_revision INTEGER NOT NULL,
        label_cutoff_event_seq INTEGER NOT NULL,data_json TEXT NOT NULL,checksum TEXT NOT NULL,created_at TEXT NOT NULL)""",
        """CREATE TABLE annotation_ranking_runs(run_id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES annotation_projects,
        snapshot_id TEXT NOT NULL REFERENCES annotation_snapshots,candidates_json TEXT NOT NULL,job_id TEXT NOT NULL REFERENCES jobs,
        result_json TEXT,checksum TEXT,created_at TEXT NOT NULL)""",
        """CREATE TABLE annotation_reports(report_id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES annotation_projects,
        snapshot_id TEXT NOT NULL REFERENCES annotation_snapshots,run_id TEXT NOT NULL REFERENCES annotation_ranking_runs,
        job_id TEXT NOT NULL REFERENCES jobs,result_json TEXT,checksum TEXT,created_at TEXT NOT NULL)""",
        "CREATE INDEX annotation_pairs_project ON annotation_pair_reviews(project_id,pair_id)",
        "CREATE INDEX audit_entity_history ON audit_events(entity_id,event_seq DESC)",
    ]:
        op.execute(sql)
    connection = op.get_bind()
    for project in (
        connection.execute(text("SELECT project_id,created_at FROM annotation_projects")).mappings().all()
    ):
        pid = project["project_id"]
        version = str(uuid5(NAMESPACE_URL, pid + "/initial-clusters"))
        connection.execute(
            text("INSERT INTO annotation_cluster_versions VALUES(:v,:p,NULL,:t)"),
            {"v": version, "p": pid, "t": project["created_at"]},
        )
        for aid in (
            connection.execute(
                text("SELECT asset_id FROM annotation_project_assets WHERE project_id=:p"), {"p": pid}
            )
            .scalars()
            .all()
        ):
            connection.execute(
                text("INSERT INTO annotation_cluster_members VALUES(:v,:a,:g)"),
                {"v": version, "a": aid, "g": str(uuid5(NAMESPACE_URL, pid + "/" + aid))},
            )
        connection.execute(
            text("INSERT INTO annotation_cluster_state(project_id,cluster_version) VALUES(:p,:v)"),
            {"p": pid, "v": version},
        )


def downgrade():
    raise RuntimeError("Restore a verified backup; do not erase evaluation evidence")
