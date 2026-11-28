"""Manual fixed-member albums and polymorphic one-shot selection usage."""

from alembic import op

revision = "0024_manual_albums"
down_revision = "0023_organization_batches"


def upgrade():
    op.execute("DROP TRIGGER immutable_asset_selection_usage")
    op.execute("DROP TRIGGER keep_asset_selection_usage")
    op.execute("ALTER TABLE asset_selection_usage RENAME TO selection_usage_0023")
    op.execute("""CREATE TABLE asset_selection_usage(
      selection_id TEXT PRIMARY KEY REFERENCES asset_selections(selection_id),
      owner TEXT NOT NULL CHECK(owner IN ('assets.organization','collections.manual_members')),
      batch_id TEXT NOT NULL,command_checksum TEXT NOT NULL,snapshot_checksum TEXT NOT NULL,
      accepted_selection_revision INTEGER NOT NULL CHECK(accepted_selection_revision>=1),created_at TEXT NOT NULL,
      UNIQUE(owner,batch_id))""")
    op.execute("INSERT INTO asset_selection_usage SELECT * FROM selection_usage_0023")
    op.execute("DROP TABLE selection_usage_0023")
    op.execute(
        "CREATE TRIGGER immutable_asset_selection_usage BEFORE UPDATE ON asset_selection_usage BEGIN SELECT RAISE(ABORT,'immutable organization record'); END"
    )
    op.execute(
        "CREATE TRIGGER keep_asset_selection_usage BEFORE DELETE ON asset_selection_usage BEGIN SELECT RAISE(ABORT,'preserve organization record'); END"
    )
    op.execute(
        """CREATE TABLE manual_albums(album_id TEXT PRIMARY KEY,name TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN ('ACTIVE','ARCHIVED')),revision INTEGER NOT NULL CHECK(revision>=1),created_at TEXT NOT NULL,updated_at TEXT NOT NULL)"""
    )
    op.execute(
        """CREATE TABLE manual_album_events(event_id TEXT PRIMARY KEY,album_id TEXT NOT NULL REFERENCES manual_albums(album_id),revision INTEGER NOT NULL CHECK(revision>=1),previous_event_id TEXT REFERENCES manual_album_events(event_id),kind TEXT NOT NULL CHECK(kind IN ('CREATE','RENAME','ARCHIVE','RESTORE','ADD','REMOVE','MOVE')),data_json TEXT NOT NULL,checksum TEXT NOT NULL,UNIQUE(album_id,revision))"""
    )
    op.execute(
        """CREATE TABLE manual_album_members(album_id TEXT NOT NULL REFERENCES manual_albums(album_id),asset_id TEXT NOT NULL REFERENCES assets(asset_id),ordinal INTEGER NOT NULL CHECK(ordinal>=0),last_event_id TEXT NOT NULL REFERENCES manual_album_events(event_id),PRIMARY KEY(album_id,asset_id),UNIQUE(album_id,ordinal))"""
    )
    op.execute(
        """CREATE TABLE manual_member_batches(batch_id TEXT PRIMARY KEY,album_id TEXT NOT NULL REFERENCES manual_albums(album_id),selection_id TEXT NOT NULL UNIQUE REFERENCES asset_selections(selection_id),command_json TEXT NOT NULL,command_checksum TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),created_at TEXT NOT NULL)"""
    )
    op.execute(
        """CREATE TABLE manual_member_attempts(attempt_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES manual_member_batches(batch_id),sequence INTEGER NOT NULL CHECK(sequence>=1),retry_of_attempt_id TEXT REFERENCES manual_member_attempts(attempt_id),job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id),targets_json TEXT NOT NULL,checksum TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(batch_id,sequence),UNIQUE(attempt_id,batch_id))"""
    )
    op.execute(
        """CREATE TABLE manual_member_results(attempt_id TEXT NOT NULL,asset_id TEXT NOT NULL REFERENCES assets(asset_id),batch_id TEXT NOT NULL,outcome TEXT NOT NULL CHECK(outcome IN ('SUCCESS','NO_CHANGE','SKIPPED','FAILED')),reason_code TEXT,event_id TEXT UNIQUE REFERENCES manual_album_events(event_id),data_json TEXT NOT NULL,checksum TEXT NOT NULL,PRIMARY KEY(attempt_id,asset_id),FOREIGN KEY(attempt_id,batch_id) REFERENCES manual_member_attempts(attempt_id,batch_id),CHECK((outcome='SUCCESS' AND event_id IS NOT NULL) OR(outcome!='SUCCESS' AND event_id IS NULL)))"""
    )
    op.execute(
        "CREATE UNIQUE INDEX one_manual_member_success ON manual_member_results(batch_id,asset_id) WHERE outcome IN ('SUCCESS','NO_CHANGE')"
    )
    for table in ("manual_album_events", "manual_member_attempts", "manual_member_results"):
        op.execute(
            f"CREATE TRIGGER immutable_{table} BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'immutable manual record'); END"
        )
        op.execute(
            f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'preserve manual record'); END"
        )
    op.execute(
        "CREATE TRIGGER immutable_manual_member_command BEFORE UPDATE OF batch_id,album_id,selection_id,command_json,command_checksum,created_at ON manual_member_batches BEGIN SELECT RAISE(ABORT,'immutable manual command'); END"
    )
    for table in ("manual_member_batches", "manual_albums"):
        op.execute(
            f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'preserve manual record'); END"
        )


def downgrade():
    raise RuntimeError("Restore a matching backup; album history must not be erased")
