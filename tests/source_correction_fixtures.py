"""Recreate pre-D4 schema only in disposable synthetic fixtures."""

from sqlalchemy import text


def legacy_corrections(connection):
    remove_read_integrity(connection)
    connection.execute(text("PRAGMA defer_foreign_keys=ON"))
    connection.execute(
        text(
            "CREATE TABLE events_legacy(event_id TEXT PRIMARY KEY,asset_id TEXT NOT NULL REFERENCES assets,target_key TEXT NOT NULL,action TEXT NOT NULL,lane TEXT NOT NULL,target_event_id TEXT REFERENCES events_legacy,revision INTEGER NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(asset_id,target_key,revision))"
        )
    )
    connection.execute(
        text(
            "INSERT INTO events_legacy SELECT event_id,asset_id,target_key,action,lane,target_event_id,revision,reason,created_at FROM tag_correction_events"
        )
    )
    connection.execute(text("DROP TABLE tag_correction_events"))
    connection.execute(text("ALTER TABLE events_legacy RENAME TO tag_correction_events"))
    connection.execute(
        text("CREATE INDEX tag_correction_target ON tag_correction_events(asset_id,target_key,revision)")
    )
    for column in ("review_context_version", "sources_json", "source_set_id"):
        connection.execute(text("ALTER TABLE tag_review_feedback DROP COLUMN " + column))


def remove_read_integrity(connection):
    # A stamped <=0016 fixture must also remove empty 0018 adjuncts. Never delete business rows.
    connection.execute(text("DELETE FROM revisions WHERE name='asset_user'"))
    for table in (
        "manual_member_results",
        "manual_member_attempts",
        "manual_member_batches",
        "manual_album_members",
        "manual_album_events",
        "manual_albums",
        "organization_batch_items",
        "organization_attempts",
        "asset_selection_usage",
        "organization_batches",
        "asset_selection_snapshots",
        "asset_selections",
        "asset_organization_events",
        "ingest_handoff_publications",
        "ingest_handoff_groups",
        "ingest_handoffs",
        "ingest_tag_intents",
        "ingest_results",
        "ingest_item_history",
        "ingest_items",
        "ingest_attempts",
        "ingest_batches",
        "ingest_preparations",
    ):
        exists = connection.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"), {"n": table}
        ).first()
        if exists:
            assert connection.execute(text("SELECT count(*) FROM " + table)).scalar() == 0
            connection.execute(text("DROP TABLE " + table))
    for name in (
        connection.execute(
            text("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'read_integrity_%'")
        )
        .scalars()
        .all()
    ):
        connection.execute(text('DROP TRIGGER "' + name.replace('"', '""') + '"'))
    connection.execute(text("DROP TABLE IF EXISTS tag_read_integrity"))
