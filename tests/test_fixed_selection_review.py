"""Adversarial B2.1 boundaries using synthetic libraries only."""

import threading

import pytest
from sqlalchemy import text
from test_annotations_api import post
from test_fixed_selections import detail, prepare
from test_local_browse import browse, setup

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from services.worker.main import run_worker


def test_receipt_identity_hash_binds_explicit_ids_and_page_context(container, client, source):
    setup(container, client, source)
    selection, body = prepare(client, "EXPLICIT_IDS", key="identity")
    expected = {
        "scope": "EXPLICIT_IDS",
        "asset_ids": body["asset_ids"],
        "page_cursor": None,
        "page_limit": 30,
    }
    assert selection["input_identity_hash"] == checksum(expected)
    run_worker(container, once=True)
    assert detail(client, selection)["input_identity_hash"] == selection["input_identity_hash"]
    assert post(client, "/api/asset-selections", body, key="identity", status=202) == selection


@pytest.mark.parametrize("scope", ["EXPLICIT_IDS", "CURRENT_PAGE", "ALL_MATCHING"])
def test_hidden_before_freeze_cannot_enter_any_scope(container, client, source, scope):
    setup(container, client, source)
    original = browse(client, limit=1)
    aid = original["items"][0]["asset_id"]
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:a"), {"a": aid})
        container.store.bump(tx)
    current = browse(client, limit=1)
    current["items"] = original["items"]  # Malicious IDs with otherwise-current watermarks.
    selection, _ = prepare(client, scope, page=current)
    run_worker(container, once=True)
    result = detail(client, selection)
    assert result["state"] == "FAILED" and result["snapshot_checksum"] is None
    assert (
        result["error"]["code"]
        == {
            "EXPLICIT_IDS": "SELECTION_SCOPE_MISMATCH",
            "CURRENT_PAGE": "SELECTION_PAGE_MISMATCH",
            "ALL_MATCHING": "SELECTION_EMPTY",
        }[scope]
    )


def test_recovered_worker_never_refreshes_original_watermarks(container, client, source):
    setup(container, client, source)
    selection, body = prepare(client, key="recover-original")
    job = container.jobs.claim("stopped")
    stop = threading.Event()
    stop.set()
    container.selections.run(job, stop)
    aid = browse(client)["items"][0]["asset_id"]
    post(client, f"/api/assets/{aid}/organization", {"expected_revision": 0, "favorite": True, "note": ""})
    container.store.begin_epoch()
    run_worker(container, once=True)
    assert detail(client, selection)["error"]["code"] == "SELECTION_STALE"
    assert post(client, "/api/asset-selections", body, key="recover-original", status=202) == selection
    assert len(client.get("/api/asset-selections").json()["items"]) == 1


def test_cancelled_snapshot_restores_with_same_identity_and_hash(container, client, source, tmp_path):
    setup(container, client, source)
    selection, _ = prepare(client)
    run_worker(container, once=True)
    ready = detail(client, selection)
    post(
        client,
        f"/api/asset-selections/{selection['selection_id']}/cancel",
        {"expected_revision": ready["revision"]},
    )
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(container.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    try:
        with restored.store.read() as tx:
            result = restored.selections.get(tx, selection["selection_id"])
            assert result["state"] == "CANCELLED"
            assert result["snapshot_checksum"] == ready["snapshot_checksum"]
            assert not result["available_actions"]["cancel"]["allowed"]
            assert restored.selections.items(tx, selection["selection_id"], None, 50)["items"]
    finally:
        restored.store.engine.dispose()


@pytest.mark.parametrize(
    "field,value",
    [("checkpoint_json", "[]"), ("payload_json", "null"), ("error_json", "[]"), ("checkpoint_json", "{")],
)
@pytest.mark.parametrize("ready", [False, True])
def test_malformed_job_records_fail_closed(container, client, source, tmp_path, field, value, ready):
    setup(container, client, source)
    selection, _ = prepare(client)
    if ready:
        run_worker(container, once=True)
    with container.store.write() as tx:
        tx.connection.execute(
            text(f"UPDATE jobs SET {field}=:v WHERE job_id=:j"), {"v": value, "j": selection["job_id"]}
        )
    response = client.get(f"/api/asset-selections/{selection['selection_id']}")
    assert response.status_code == 409 and response.json()["error"]["code"] == "SELECTION_CORRUPT"
    with pytest.raises(PVIError) as exc:
        maintenance().backup(container.store, container.settings.data_dir, tmp_path / "backup")
    assert exc.value.code == "BACKUP_CORRUPT"
