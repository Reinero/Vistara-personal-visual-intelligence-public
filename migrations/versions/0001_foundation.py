"""M1 foundation; tables owned by platform, assets, and jobs respectively."""

from alembic import op

revision = "0001_foundation"
down_revision = None


def upgrade():
    statements = [
        "CREATE TABLE app_state (name TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE revisions (name TEXT PRIMARY KEY, value INTEGER NOT NULL)",
        """CREATE TABLE runtime_instances (role TEXT PRIMARY KEY,instance_id TEXT NOT NULL,boot_epoch TEXT NOT NULL,
        heartbeat_at REAL NOT NULL,build_id TEXT NOT NULL,config_hash TEXT NOT NULL)""",
        """CREATE TABLE operation_receipts (method TEXT NOT NULL,path TEXT NOT NULL,key TEXT NOT NULL,
        request_hash TEXT NOT NULL,http_status INTEGER NOT NULL,result_json TEXT NOT NULL,created_at TEXT NOT NULL,
        PRIMARY KEY(method,path,key))""",
        """CREATE TABLE libraries (library_id TEXT PRIMARY KEY,root TEXT NOT NULL,root_key TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,revision INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL)""",
        """CREATE TABLE assets (asset_id TEXT PRIMARY KEY,sha256 TEXT UNIQUE NOT NULL,format TEXT NOT NULL,
        width INTEGER NOT NULL,height INTEGER NOT NULL,phash TEXT,created_at TEXT NOT NULL,thumbnail_ref TEXT)""",
        """CREATE TABLE asset_files (file_id TEXT PRIMARY KEY,library_id TEXT NOT NULL REFERENCES libraries(library_id),
        normalized_path TEXT NOT NULL,asset_id TEXT REFERENCES assets(asset_id),size INTEGER,mtime_ns INTEGER,
        last_seen_scan TEXT,status TEXT NOT NULL CHECK(status IN ('AVAILABLE','MISSING','UNREADABLE','DISABLED')),
        status_before_disable TEXT,error_code TEXT,revision INTEGER NOT NULL DEFAULT 1,
        UNIQUE(library_id,normalized_path))""",
        "CREATE INDEX asset_files_asset ON asset_files(asset_id,status)",
        """CREATE TABLE asset_visibility (asset_id TEXT PRIMARY KEY REFERENCES assets(asset_id),
        hidden INTEGER NOT NULL DEFAULT 0,revision INTEGER NOT NULL DEFAULT 1)""",
        """CREATE TABLE jobs (job_id TEXT PRIMARY KEY,kind TEXT NOT NULL,payload_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('QUEUED','RUNNING','SUCCEEDED','PARTIAL','FAILED','CANCELLED')),
        attempts INTEGER NOT NULL DEFAULT 0,lease_token TEXT,lease_until REAL,lease_owner TEXT,boot_epoch TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
        checkpoint_json TEXT NOT NULL DEFAULT '{}',error_json TEXT,library_id TEXT REFERENCES libraries(library_id),
        retry_of TEXT REFERENCES jobs(job_id))""",
        "CREATE INDEX jobs_queue ON jobs(state,created_at)",
        """CREATE TABLE job_items (job_id TEXT NOT NULL REFERENCES jobs(job_id),item_key TEXT NOT NULL,
        state TEXT NOT NULL,error_code TEXT,asset_id TEXT REFERENCES assets(asset_id),
        PRIMARY KEY(job_id,item_key))""",
    ]
    for sql in statements:
        op.execute(sql)


def downgrade():
    raise RuntimeError(
        "Use a verified backup to restore this initial schema; destructive downgrade is disabled"
    )
