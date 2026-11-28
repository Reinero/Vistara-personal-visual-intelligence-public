"""Plan-scoped human confirmations and TEST snapshots; execution stays closed."""

from alembic import op

revision = "0008_sealed_collection"
down_revision = "0007_sealed_access"


def upgrade():
    op.execute("""CREATE TABLE retrieval_query_reviews (
        query_version TEXT PRIMARY KEY REFERENCES annotation_queries(query_version),
        plan_id TEXT NOT NULL REFERENCES retrieval_plans(plan_id),
        confirmed INTEGER NOT NULL CHECK(confirmed IN (0,1)), revision INTEGER NOT NULL,
        updated_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE retrieval_collection_state (
        plan_id TEXT PRIMARY KEY REFERENCES retrieval_plans(plan_id),
        stopped INTEGER NOT NULL CHECK(stopped=1), created_at TEXT NOT NULL)""")
    op.execute("PRAGMA defer_foreign_keys=ON")
    conn = op.get_bind()
    sql = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name='annotation_snapshots'").scalar_one()
    sql = sql.replace("annotation_snapshots", "annotation_snapshots_c03", 1)
    assert "purpose='DEVELOPMENT'" in sql
    sql = sql.replace("purpose='DEVELOPMENT'", "purpose IN ('DEVELOPMENT','TEST')")
    op.execute(sql)
    op.execute("INSERT INTO annotation_snapshots_c03 SELECT * FROM annotation_snapshots")
    op.execute("DROP TABLE annotation_snapshots")
    op.execute("ALTER TABLE annotation_snapshots_c03 RENAME TO annotation_snapshots")
    if conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("Sealed snapshot migration failed foreign key validation")
    op.execute("PRAGMA defer_foreign_keys=OFF")


def downgrade():
    raise RuntimeError("Restore a verified backup; do not discard sealed judgments")
