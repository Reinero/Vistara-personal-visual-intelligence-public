"""Evaluation annotation A; platform audit sequence. No vision dependencies."""

from alembic import op

revision = "0003_annotations"
down_revision = "0002_visual_search"


def upgrade():
    statements = [
        """CREATE TABLE audit_events(event_seq INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,
        entity_id TEXT NOT NULL,local_user_id TEXT NOT NULL,data_json TEXT NOT NULL,created_at TEXT NOT NULL)""",
        """CREATE TABLE annotation_projects(project_id TEXT PRIMARY KEY,name TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK(purpose='DEVELOPMENT'),state TEXT NOT NULL,
        previous_state TEXT,source_json TEXT NOT NULL,source_catalog_revision INTEGER NOT NULL,
        pool_hash TEXT NOT NULL,protocol_version TEXT NOT NULL,dataset_version TEXT,
        query_set_hash TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 1,
        annotation_revision INTEGER NOT NULL DEFAULT 1,cluster_revision INTEGER NOT NULL DEFAULT 0,
        job_id TEXT REFERENCES jobs(job_id),created_at TEXT NOT NULL,updated_at TEXT NOT NULL)""",
        """CREATE TABLE annotation_project_assets(project_id TEXT NOT NULL REFERENCES annotation_projects,
        asset_id TEXT NOT NULL REFERENCES assets,asset_sha256 TEXT NOT NULL,ordinal INTEGER NOT NULL,
        asset_reviewed INTEGER NOT NULL DEFAULT 0,review_revision INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(project_id,asset_id))""",
        """CREATE TABLE annotation_queries(query_version TEXT PRIMARY KEY,logical_query_id TEXT NOT NULL,
        project_id TEXT NOT NULL REFERENCES annotation_projects,intent_id TEXT NOT NULL,language TEXT NOT NULL,
        category TEXT NOT NULL,text TEXT NOT NULL,review_status TEXT NOT NULL DEFAULT 'PENDING',
        supersedes_version TEXT REFERENCES annotation_queries,retired INTEGER NOT NULL DEFAULT 0,
        ordinal INTEGER NOT NULL,revision INTEGER NOT NULL DEFAULT 1)""",
        "CREATE UNIQUE INDEX annotation_current_query ON annotation_queries(logical_query_id) WHERE retired=0",
        """CREATE TABLE annotation_items(item_id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES annotation_projects,
        query_version TEXT NOT NULL REFERENCES annotation_queries,asset_id TEXT NOT NULL REFERENCES assets,
        ordinal INTEGER NOT NULL,last_event_id TEXT,current_effective_event_id TEXT,revision INTEGER NOT NULL DEFAULT 0,
        UNIQUE(project_id,query_version,asset_id))""",
        """CREATE TABLE annotation_events(event_id TEXT PRIMARY KEY,item_id TEXT NOT NULL REFERENCES annotation_items,
        event_seq INTEGER NOT NULL UNIQUE REFERENCES audit_events(event_seq),local_user_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('GRADE','SKIP','CORRECT','RETRACT')),
        decision TEXT CHECK(decision IN ('GRADE','SKIP')),grade INTEGER,
        skip_reason TEXT,preview_kind TEXT,target_event_id TEXT REFERENCES annotation_events,
        previous_effective_event_id TEXT REFERENCES annotation_events,created_at TEXT NOT NULL,
        CHECK((kind='RETRACT' AND decision IS NULL AND grade IS NULL) OR
        (decision='GRADE' AND grade IN (0,1,2) AND skip_reason IS NULL) OR
        (decision='SKIP' AND grade IS NULL AND skip_reason IS NOT NULL)))""",
        "CREATE INDEX annotation_events_item ON annotation_events(item_id,event_seq)",
        "CREATE INDEX annotation_items_project ON annotation_items(project_id,query_version,ordinal)",
        """CREATE TABLE annotation_issues(issue_id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES annotation_projects,
        query_version TEXT REFERENCES annotation_queries,asset_id TEXT REFERENCES assets,item_id TEXT REFERENCES annotation_items,
        type TEXT NOT NULL,description TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'OPEN',resolution TEXT,
        revision INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL)""",
        """CREATE TABLE annotation_issue_comments(comment_id TEXT PRIMARY KEY,issue_id TEXT NOT NULL REFERENCES annotation_issues,
        text TEXT NOT NULL,created_at TEXT NOT NULL)""",
        """CREATE TABLE annotation_positions(local_user_id TEXT NOT NULL,project_id TEXT NOT NULL REFERENCES annotation_projects,
        view_session_id TEXT NOT NULL,item_id TEXT NOT NULL REFERENCES annotation_items,revision INTEGER NOT NULL,
        updated_at TEXT NOT NULL,PRIMARY KEY(local_user_id,project_id,view_session_id))""",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade():
    raise RuntimeError("Restore a verified backup; never discard annotation history")
