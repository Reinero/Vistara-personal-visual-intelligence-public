"""Permanent consumption and unified report links for sealed retrieval."""

from alembic import op

revision = "0009_sealed_execution"
down_revision = "0008_sealed_collection"


def upgrade():
    op.execute("PRAGMA defer_foreign_keys=ON")
    conn = op.get_bind()
    sql = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name='retrieval_plans'").scalar_one()
    assert "'DRAFT','LOCKED'" in sql
    op.execute(
        sql.replace("retrieval_plans", "retrieval_plans_next", 1).replace(
            "'DRAFT','LOCKED'", "'DRAFT','LOCKED','RUNNING','COMPLETED','FAILED'"
        )
    )
    op.execute("INSERT INTO retrieval_plans_next SELECT * FROM retrieval_plans")
    op.execute("DROP TABLE retrieval_plans")
    op.execute("ALTER TABLE retrieval_plans_next RENAME TO retrieval_plans")
    op.execute("""CREATE TABLE retrieval_consumptions (
        plan_id TEXT PRIMARY KEY REFERENCES retrieval_plans, batch_id TEXT NOT NULL UNIQUE REFERENCES retrieval_batches,
        plan_checksum TEXT NOT NULL, initial_snapshot_checksum TEXT NOT NULL, consumed_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE retrieval_execution_runs (
        execution_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES retrieval_plans,
        snapshot_id TEXT NOT NULL REFERENCES annotation_snapshots, snapshot_checksum TEXT NOT NULL,
        ranking_run_id TEXT NOT NULL UNIQUE REFERENCES annotation_ranking_runs,
        report_id TEXT NOT NULL UNIQUE REFERENCES evaluation_reports, job_id TEXT NOT NULL REFERENCES jobs,
        previous_execution_id TEXT REFERENCES retrieval_execution_runs,
        revision_reason TEXT NOT NULL, build_id TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(plan_id,snapshot_id))""")
    if conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("Sealed execution migration failed FK validation")
    op.execute("PRAGMA defer_foreign_keys=OFF")


def downgrade():
    raise RuntimeError("Restore a verified backup; consumption cannot be released")
