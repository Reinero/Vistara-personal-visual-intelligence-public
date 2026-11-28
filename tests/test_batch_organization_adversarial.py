"""Independent B2.2 adversarial probes for persisted outcome claims."""

import json
import sqlite3

import pytest
from test_annotations_api import post
from test_local_browse import browse
from test_organization_batches import accept, control, get, ready, two

from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError, now
from pvi_core.platform.adapters.batch_backup import validate_organization_batches
from services.worker.main import run_worker


def assert_corrupt(c, api, batch):
    response = api.get("/api/organization-batches/" + batch["batch_id"])
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ORGANIZATION_BATCH_CORRUPT"
    with pytest.raises(PVIError) as exc:
        validate_organization_batches(c.store.path)
    assert exc.value.code == "BACKUP_CORRUPT"


def test_retry_success_cannot_relabel_prior_permanent_conflict_as_all_success(
    container, client, source, monkeypatch
):
    selection = two(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True})
    assets = browse(client)["items"]
    post(
        client,
        "/api/assets/" + assets[0]["asset_id"] + "/organization",
        {"expected_revision": 0, "favorite": False, "note": "later edit"},
    )
    original = container.assets.organize

    def fail_once(*args, **kwargs):
        raise OSError("synthetic transient IO")

    monkeypatch.setattr(container.assets, "organize", fail_once)
    run_worker(container, once=True)
    first = get(client, batch)
    assert first["counts"]["conflict"] == 1 and first["counts"]["failed"] == 1
    monkeypatch.setattr(container.assets, "organize", original)
    control(client, first, "retry")
    run_worker(container, once=True)
    last = get(client, batch)
    assert last["state"] == "PARTIAL" and last["counts"]["success"] == 1 and last["counts"]["conflict"] == 1
    with sqlite3.connect(container.store.path) as db:
        db.execute("UPDATE jobs SET state='SUCCEEDED' WHERE job_id=?", (last["job_id"],))
    assert_corrupt(container, client, batch)


def test_undo_no_change_cannot_claim_reversal_without_an_event(container, client, source):
    selection = ready(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True})
    run_worker(container, once=True)
    undone = control(client, get(client, batch), "undo")
    aid = browse(client)["items"][0]["asset_id"]
    result = {
        "format_version": 1,
        "attempt_id": undone["latest_attempt_id"],
        "batch_id": batch["batch_id"],
        "asset_id": aid,
        "mode": "UNDO",
        "outcome": "NO_CHANGE",
        "reason_code": None,
        "event_id": None,
        "created_at": now(),
    }
    with sqlite3.connect(container.store.path) as db:
        db.execute(
            "INSERT INTO organization_batch_items VALUES(?,?,?,'UNDO','NO_CHANGE',NULL,?,?)",
            (result["attempt_id"], aid, batch["batch_id"], canonical(result), checksum(result)),
        )
        db.execute(
            "UPDATE jobs SET state='SUCCEEDED',checkpoint_json=? WHERE job_id=?",
            (json.dumps({"stage": "UNDO", "processed": 1, "total": 1}), undone["job_id"]),
        )
    assert client.get("/api/assets/" + aid + "/organization").json()["favorite"] is True
    assert_corrupt(container, client, batch)


def test_success_reason_cannot_claim_an_unrelated_failure(container, client, source):
    selection = ready(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True})
    run_worker(container, once=True)
    with sqlite3.connect(container.store.path) as db:
        trigger = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='immutable_organization_batch_items'"
        ).fetchone()[0]
        db.execute("DROP TRIGGER immutable_organization_batch_items")
        result = json.loads(db.execute("SELECT data_json FROM organization_batch_items").fetchone()[0])
        result["reason_code"] = "ITEM_IO_ERROR"
        db.execute(
            "UPDATE organization_batch_items SET data_json=?,checksum=?",
            (canonical(result), checksum(result)),
        )
        db.execute(trigger)
    assert_corrupt(container, client, batch)


@pytest.mark.parametrize("phase", ["APPLY", "UNDO"])
def test_mid_attempt_backup_restores_original_scope_without_duplicate_events(
    container, client, source, tmp_path, monkeypatch, phase
):
    import threading

    from sqlalchemy import text

    from pvi_core.bootstrap.container import build, maintenance

    selection = two(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True})
    if phase == "UNDO":
        run_worker(container, once=True)
        control(client, get(client, batch), "undo")
    stop = threading.Event()
    original = container.jobs.checkpoint

    def stop_after_committed_item(tx, job_id, token, checkpoint):
        original(tx, job_id, token, checkpoint)
        if checkpoint.get("stage") == phase:
            stop.set()

    monkeypatch.setattr(container.jobs, "checkpoint", stop_after_committed_item)
    run_worker(container, stopping=stop, once=True)
    pending = get(client, batch)
    assert pending["state"] == "RUNNING" and pending["counts"]["success"] == 1
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(container.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    try:
        restored.store.begin_epoch()
        run_worker(restored, once=True)
        with restored.store.read() as tx:
            completed = restored.organization_batches.get(tx, batch["batch_id"])
            assert completed["phase"] == phase and completed["state"] == "SUCCEEDED"
            assert completed["counts"]["success"] == 2
            assert tx.connection.execute(
                text("SELECT count(*) FROM asset_organization_events")
            ).scalar_one() == (2 if phase == "APPLY" else 4)
        validate_organization_batches(restored.store.path)
    finally:
        restored.store.engine.dispose()


def test_external_edit_causes_undo_conflict_but_remains_backup_compatible(
    container, client, source, tmp_path
):
    from pvi_core.bootstrap.container import maintenance

    selection = ready(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True})
    run_worker(container, once=True)
    aid = browse(client)["items"][0]["asset_id"]
    post(
        client,
        "/api/assets/" + aid + "/organization",
        {"expected_revision": 1, "favorite": True, "note": "keep later note"},
    )
    control(client, get(client, batch), "undo")
    run_worker(container, once=True)
    result = get(client, batch)
    assert result["phase"] == "UNDO" and result["counts"]["conflict"] == 1
    assert client.get("/api/assets/" + aid + "/organization").json()["note"] == "keep later note"
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "conflict-backup")
    maintenance().restore(tmp_path / "conflict-backup", tmp_path / "conflict-restored")
