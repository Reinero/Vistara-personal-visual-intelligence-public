"""Independent impossible-state probes against the B2.3 persisted graph."""

import pytest
from test_manual_album_capacity import seed_full_album
from test_manual_albums_contract import album_get, select

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.manual_backup import validate_manual_albums


def test_full_album_cannot_claim_an_impossible_pending_add_graph(container, client, tmp_path):
    value = seed_full_album(container, client, tmp_path)
    current = album_get(client, value)
    selection = select(container, client, ["bench-asset-10000"])
    command = {
        "format_version": 1,
        "operation": "ADD",
        "album_id": value["album_id"],
        "album_revision_at_accept": current["revision"],
        "selection_id": selection["selection_id"],
        "snapshot_checksum": selection["snapshot_checksum"],
    }
    # Simulate a defective writer while preserving all hashes, FKs, immutable
    # triggers, usage binding, original targets, job identity and checkpoints.
    with container.store.write() as tx:
        records = container.manual_member_batches.records
        records.create(tx, "impossible-capacity", command)
        container.selections.claim_selection(
            tx,
            "collections.manual_members",
            "impossible-capacity",
            checksum(command),
            selection["selection_id"],
            selection["snapshot_checksum"],
            selection["revision"],
        )
        container.manual_member_batches.new_attempt(
            tx,
            records.batch(tx, "impossible-capacity"),
            [{"ordinal": 0, "asset_id": "bench-asset-10000"}],
            [],
            current["revision"],
        )
    response = client.get("/api/manual-member-batches/impossible-capacity")
    backup_error = None
    try:
        validate_manual_albums(container.store.path)
    except PVIError as exc:
        backup_error = exc.code
    assert (response.status_code, backup_error) == (409, "BACKUP_CORRUPT"), response.text


def test_cancel_requested_cannot_be_marked_successful_in_manual_graph(container, client, source):
    import sqlite3

    from test_manual_albums_contract import filled

    container.settings.modules.collections = True
    filled(container, client, source, 1)
    with sqlite3.connect(container.store.path) as db:
        batch_id = db.execute("SELECT batch_id FROM manual_member_batches").fetchone()[0]
        db.execute("UPDATE jobs SET cancel_requested=1 WHERE kind='collections.manual_members'")
    response = client.get("/api/manual-member-batches/" + batch_id)
    backup_error = None
    try:
        validate_manual_albums(container.store.path)
    except PVIError as exc:
        backup_error = exc.code
    assert (response.status_code, backup_error) == (409, "BACKUP_CORRUPT"), response.text


def test_schema23_cannot_hide_orphan_future_owner_usage(container, client, source, tmp_path):
    import sqlite3

    from test_manual_albums_contract import filled

    from pvi_core.bootstrap.container import maintenance

    container.settings.modules.collections = True
    filled(container, client, source, 1)
    with sqlite3.connect(container.store.path) as db:
        for table in (
            "manual_member_results",
            "manual_member_attempts",
            "manual_member_batches",
            "manual_album_members",
            "manual_album_events",
            "manual_albums",
        ):
            db.execute("DROP TABLE " + table)
        db.execute("DELETE FROM jobs WHERE kind='collections.manual_members'")
        db.execute("UPDATE alembic_version SET version_num='0023_organization_batches'")
        assert (
            db.execute("SELECT owner FROM asset_selection_usage").fetchone()[0]
            == "collections.manual_members"
        )
    with pytest.raises(PVIError) as exc:
        maintenance().backup(container.store, container.settings.data_dir, tmp_path / "must-reject")
    assert exc.value.code == "BACKUP_CORRUPT"
