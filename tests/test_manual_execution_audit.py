from pathlib import Path

import pytest
from test_annotations_api import post
from test_manual_albums_contract import accept, album, batch_get, members, pool, select

from services.worker.main import run_worker


@pytest.mark.parametrize("when", ["before_accept", "after_accept"])
def test_favorite_note_changes_do_not_disqualify_manual_members(container, client, source, when):
    container.settings.modules.collections = True
    ids = pool(container, client, source)
    book = album(client)
    snapshot = select(container, client, ids)
    if when == "after_accept":
        batch = accept(client, book, snapshot)
    post(
        client,
        f"/api/assets/{ids[0]}/organization",
        {"expected_revision": 0, "favorite": True, "note": "independent user fact"},
    )
    if when == "before_accept":
        batch = accept(client, book, snapshot)
    run_worker(container, once=True)
    result = batch_get(client, batch)
    assert result["state"] == "SUCCEEDED" and result["counts"]["success"] == len(ids), result
    assert {m["asset_id"] for m in members(client, book)["items"]} == set(ids)
    facts = client.get(f"/api/assets/{ids[0]}/organization").json()
    assert facts["favorite"] and facts["note"] == "independent user fact" and facts["revision"] == 1


def test_retry_rechecks_capacity_before_new_attempt(container, client, tmp_path):
    import hashlib

    from sqlalchemy import text
    from test_manual_album_capacity import seed_full_album
    from test_manual_albums_contract import album_get, batch_control

    value = seed_full_album(container, client, tmp_path, count=9999)
    pending = accept(client, value, select(container, client, ["bench-asset-09999"]))
    batch_control(client, pending, "cancel")
    with container.store.write() as tx:
        file = tx.connection.execute(
            text("SELECT library_id,normalized_path FROM asset_files LIMIT 1")
        ).first()
        tx.connection.execute(
            text(
                "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) VALUES('filler',:h,'PNG',64,64,:t)"
            ),
            {"h": hashlib.sha256(b"filler").hexdigest(), "t": "2026-11-01T00:00:00+00:00"},
        )
        tx.connection.execute(text("INSERT INTO asset_visibility(asset_id) VALUES('filler')"))
        tx.connection.execute(
            text(
                "INSERT INTO asset_files(file_id,library_id,normalized_path,asset_id,size,mtime_ns,status) VALUES('filler-file',:l,:p,'filler',1024,1,'AVAILABLE')"
            ),
            {"l": file[0], "p": str(Path(file[1]).with_name("filler.png"))},
        )
        container.store.bump(tx)
    filled = accept(client, value, select(container, client, ["filler"]))
    run_worker(container, once=True)
    assert batch_get(client, filled)["state"] == "SUCCEEDED"
    current = batch_get(client, pending)
    result = client.post(
        f"/api/manual-member-batches/{pending['batch_id']}/retry",
        json={
            "expected_revision": current["revision"],
            "expected_attempt_id": current["latest_attempt_id"],
            "expected_album_revision": album_get(client, value)["revision"],
        },
        headers={"Idempotency-Key": "full-retry"},
    )
    assert result.status_code == 409 and result.json()["error"]["code"] == "ALBUM_CAPACITY_EXCEEDED", (
        result.text
    )
    after = batch_get(client, pending)
    assert not after["available_actions"]["retry"]["allowed"]
    assert after["available_actions"]["retry"]["reason_code"] == "ALBUM_CAPACITY_EXCEEDED"
    assert after["attempt_count"] == 1 and after["revision"] == current["revision"]

    # Freeing capacity is a legitimate recovery, not a permanent corruption.
    from test_manual_albums_contract import member_select

    victim = members(client, value)["items"][0]["asset_id"]
    removal = accept(client, value, member_select(container, client, value, [victim]), operation="REMOVE")
    run_worker(container, once=True)
    assert batch_get(client, removal)["state"] == "SUCCEEDED"
    reopened = batch_get(client, pending)
    assert reopened["available_actions"]["retry"]["allowed"]
    batch_control(client, pending, "retry")
    run_worker(container, once=True)
    assert batch_get(client, pending)["state"] == "SUCCEEDED"
    assert album_get(client, value)["member_count"] == 10000
