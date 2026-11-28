"""Plan-scoped TEST reads and permanent query-purpose history."""

from alembic import op

revision = "0007_sealed_access"
down_revision = "0006_retrieval_plans"


def upgrade():
    # Foreign keys are deferred, not disabled. Copy before dropping the parent,
    # restore the same table name before the enclosing transaction commits.
    op.execute("PRAGMA defer_foreign_keys=ON")
    conn = op.get_bind()
    sql = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name='annotation_projects'").scalar_one()
    sql = sql.replace("annotation_projects", "annotation_projects_c02", 1).replace(
        "CHECK(purpose='DEVELOPMENT')", "CHECK(purpose IN ('DEVELOPMENT','TEST'))"
    )
    op.execute(sql)
    op.execute("INSERT INTO annotation_projects_c02 SELECT * FROM annotation_projects")
    op.execute("DROP TABLE annotation_projects")
    op.execute("ALTER TABLE annotation_projects_c02 RENAME TO annotation_projects")
    op.execute("""CREATE TABLE retrieval_query_purposes (
        material_key TEXT PRIMARY KEY, purpose TEXT NOT NULL CHECK(purpose IN ('DEVELOPMENT','TEST')),
        origin TEXT NOT NULL, created_at TEXT NOT NULL)""")
    op.execute("""CREATE TABLE retrieval_project_links (
        plan_id TEXT PRIMARY KEY REFERENCES retrieval_plans(plan_id),
        project_id TEXT NOT NULL UNIQUE REFERENCES annotation_projects(project_id), created_at TEXT NOT NULL)""")
    op.execute("ALTER TABLE retrieval_batches ADD COLUMN provenance_json TEXT")
    op.execute("""CREATE TABLE retrieval_exposure_conflicts (
        material_key TEXT PRIMARY KEY, origin TEXT NOT NULL, created_at TEXT NOT NULL)""")
    # Source JSON includes PREPARING projects whose queries have not been inserted.
    import hashlib
    import json
    import unicodedata

    queries = [
        dict(r) for r in conn.exec_driver_sql("SELECT text,intent_id FROM annotation_queries").mappings()
    ]
    for raw in conn.exec_driver_sql("SELECT source_json FROM annotation_projects").scalars():
        queries.extend(json.loads(raw).get("queries", []))
    for q in queries:
        for kind, field in (("query_text", "text"), ("intent", "intent_id")):
            value = " ".join(unicodedata.normalize("NFKC", str(q[field])).casefold().split())
            key = hashlib.sha256(
                json.dumps({kind: value}, ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()
            conn.exec_driver_sql(
                "INSERT OR IGNORE INTO retrieval_query_purposes VALUES (?,'DEVELOPMENT','migration-0007',datetime('now'))",
                (key,),
            )
    for raw in conn.exec_driver_sql("SELECT manifest_json FROM retrieval_batches").scalars():
        for key in json.loads(raw)["material_keys"]:
            conn.exec_driver_sql(
                "INSERT OR IGNORE INTO retrieval_query_purposes VALUES (?,'TEST','legacy-test-batch',datetime('now'))",
                (key,),
            )
            if (
                conn.exec_driver_sql(
                    "SELECT purpose FROM retrieval_query_purposes WHERE material_key=?", (key,)
                ).scalar()
                == "DEVELOPMENT"
            ):
                conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO retrieval_exposure_conflicts VALUES (?,'legacy-purpose-conflict',datetime('now'))",
                    (key,),
                )
    # SQLite's deferred counter remembers DROP even after the replacement parent
    # has the same keys. Verify every actual FK before clearing that counter.
    if conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("Foreign key validation failed during sealed migration")
    op.execute("PRAGMA defer_foreign_keys=OFF")


def downgrade():
    raise RuntimeError("Restore a verified backup; never release sealed history")
