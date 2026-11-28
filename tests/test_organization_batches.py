import threading

import pytest
from PIL import Image
from sqlalchemy import text
from test_annotations_api import post
from test_fixed_selections import detail, prepare
from test_local_browse import browse, setup

from services.worker.main import run_worker


def ready(container, client, source):
    setup(container, client, source)
    selection, _ = prepare(client)
    run_worker(container, once=True)
    return detail(client, selection)


def accept(client, selection, command, key=None):
    body = {
        "batch_schema_version": 1,
        "selection_id": selection["selection_id"],
        "snapshot_checksum": selection["snapshot_checksum"],
        "expected_selection_revision": selection["revision"],
        "command": command,
    }
    return post(client, "/api/organization-batches", body, key=key, status=202), body


def get(client, batch):
    response = client.get("/api/organization-batches/" + batch["batch_id"])
    assert response.status_code == 200, response.text
    return response.json()


def control(client, batch, action, key=None):
    return post(
        client,
        "/api/organization-batches/" + batch["batch_id"] + "/" + action,
        {"expected_revision": batch["revision"], "expected_attempt_id": batch["latest_attempt_id"]},
        key=key,
    )


@pytest.mark.parametrize(
    "command",
    [
        {"operation": "SET_FAVORITE", "favorite": True, "note": None},
        {"operation": "REPLACE_NOTE", "favorite": None, "note": "私密正文😀"},
        {"operation": "CLEAR_NOTE", "favorite": None, "note": None},
    ],
)
def test_accept_process_undo_and_receipt_isolation(container, client, source, command):
    selection = ready(container, client, source)
    batch, body = accept(client, selection, command, key="once")
    assert post(client, "/api/organization-batches", body, key="once", status=202) == batch
    assert (
        client.post("/api/organization-batches", json=body, headers={"Idempotency-Key": "another"}).json()[
            "error"
        ]["code"]
        == "SELECTION_ALREADY_ACCEPTED"
    )
    assert not detail(client, selection)["available_actions"]["cancel"]["allowed"]
    run_worker(container, once=True)
    result = get(client, batch)
    assert result["state"] == "SUCCEEDED"
    assert result["counts"]["success"] + result["counts"]["no_change"] == 1
    assert "私密正文" not in str(result)
    if result["counts"]["success"]:
        control(client, result, "undo")
        run_worker(container, once=True)
        undone = get(client, batch)
        assert undone["phase"] == "UNDO" and undone["state"] == "SUCCEEDED"
        aid = browse(client)["items"][0]["asset_id"]
        facts = client.get("/api/assets/" + aid + "/organization").json()
        assert facts["favorite"] is False and facts["note"] == ""
        assert not undone["available_actions"]["undo"]["allowed"]


def two(container, client, source):
    Image.new("RGB", (25, 25), "red").save(source / "red.png")
    return ready(container, client, source)


def test_partial_cancel_retry_and_undo_retry_keep_one_scope(container, client, source, monkeypatch):
    selection = two(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None})
    original = container.jobs.checkpoint
    cancelled = []

    def cancel_after_one(tx, job_id, token, checkpoint):
        # External control observes only the committed item/checkpoint pair.
        original(tx, job_id, token, checkpoint)
        if not cancelled:
            cancelled.append(True)
            view = container.organization_batches.get(tx, batch["batch_id"])
            container.organization_batches.control(
                tx,
                batch["batch_id"],
                "cancel",
                {"expected_revision": view["revision"], "expected_attempt_id": view["latest_attempt_id"]},
            )

    monkeypatch.setattr(container.jobs, "checkpoint", cancel_after_one)
    run_worker(container, once=True)
    partial = get(client, batch)
    assert (
        partial["state"] == "CANCELLED"
        and partial["counts"]["success"] == 1
        and partial["counts"]["unprocessed"] == 1
    )
    monkeypatch.setattr(container.jobs, "checkpoint", original)
    control(client, partial, "retry")
    run_worker(container, once=True)
    applied = get(client, batch)
    assert applied["counts"]["success"] == 2 and applied["attempt_count"] == 2
    control(client, applied, "undo")
    cancelled.clear()
    monkeypatch.setattr(container.jobs, "checkpoint", cancel_after_one)
    run_worker(container, once=True)
    undone = get(client, batch)
    assert (
        undone["phase"] == "UNDO"
        and undone["counts"]["success"] == 1
        and undone["counts"]["unprocessed"] == 1
    )
    monkeypatch.setattr(container.jobs, "checkpoint", original)
    control(client, undone, "retry")
    run_worker(container, once=True)
    final = get(client, batch)
    assert final["phase"] == "UNDO" and final["counts"]["success"] == 2 and final["attempt_count"] == 4
    assert final["apply_counts"]["success"] == 2
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_organization_events")).scalar() == 4
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_usage")).scalar() == 1


def test_item_error_savepoint_rolls_back_event_before_retry(container, client, source, monkeypatch):
    selection = ready(container, client, source)
    batch, _ = accept(client, selection, {"operation": "REPLACE_NOTE", "favorite": None, "note": "private"})
    original = container.assets.organize

    def failed(*a, **kw):
        original(*a, **kw)
        raise OSError("private error must not leak")

    monkeypatch.setattr(container.assets, "organize", failed)
    run_worker(container, once=True)
    result = get(client, batch)
    assert result["counts"]["failed"] == 1 and "private" not in str(result)
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 0
    monkeypatch.setattr(container.assets, "organize", original)
    control(client, result, "retry")
    run_worker(container, once=True)
    assert get(client, batch)["counts"]["success"] == 1
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 1


def test_atomic_accept_failure_never_reserves_selection(container, client, source, monkeypatch):
    selection = ready(container, client, source)
    original = container.organization_batches.new_attempt

    def fail(*a, **k):
        original(*a, **k)
        raise OSError("synthetic")

    monkeypatch.setattr(container.organization_batches, "new_attempt", fail)
    with pytest.raises(OSError):
        accept(client, selection, {"operation": "CLEAR_NOTE", "favorite": None, "note": None})
    assert detail(client, selection)["usage"] is None
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM organization_batches")).scalar() == 0


def test_recovery_after_committed_item_does_not_repeat_success(container, client, source, monkeypatch):
    selection = two(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None})
    stop = threading.Event()
    original = container.organization_batches.records.item

    def stop_after_item(tx, data):
        original(tx, data)
        stop.set()

    monkeypatch.setattr(container.organization_batches.records, "item", stop_after_item)
    job = container.jobs.claim("interrupted")
    container.organization_batches.run(job, stop)
    assert get(client, batch)["counts"]["success"] == 1
    monkeypatch.setattr(container.organization_batches.records, "item", original)
    container.store.begin_epoch()
    run_worker(container, once=True)
    assert get(client, batch)["counts"]["success"] == 2
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 2


@pytest.mark.parametrize("damage", ["hidden", "file", "organization"])
def test_execution_rechecks_frozen_eligibility(container, client, source, damage):
    selection = ready(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None})
    aid = browse(client)["items"][0]["asset_id"]
    if damage == "organization":
        post(
            client,
            f"/api/assets/{aid}/organization",
            {"expected_revision": 0, "favorite": True, "note": "later"},
        )
    else:
        with container.store.write() as tx:
            tx.connection.execute(
                text(
                    "UPDATE asset_visibility SET hidden=1 WHERE asset_id=:a"
                    if damage == "hidden"
                    else "UPDATE asset_files SET revision=revision+1 WHERE asset_id=:a"
                ),
                {"a": aid},
            )
            container.store.bump(tx)
    run_worker(container, once=True)
    result = get(client, batch)
    assert result["counts"]["conflict" if damage == "organization" else "skipped"] == 1
    assert not result["available_actions"]["retry"]["allowed"]
    assert not result["available_actions"]["undo"]["allowed"]


def test_later_edit_blocks_old_undo_and_stale_attempt_control(container, client, source):
    selection = ready(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None})
    cancelled = control(client, batch, "cancel")
    retried = control(client, cancelled, "retry")
    response = client.post(
        f"/api/organization-batches/{batch['batch_id']}/cancel",
        json={"expected_revision": retried["revision"], "expected_attempt_id": batch["latest_attempt_id"]},
        headers={"Idempotency-Key": "old-attempt"},
    )
    assert response.status_code == 409
    run_worker(container, once=True)
    applied = get(client, batch)
    aid = browse(client)["items"][0]["asset_id"]
    post(
        client,
        f"/api/assets/{aid}/organization",
        {"expected_revision": 1, "favorite": True, "note": "keep newer edit"},
    )
    control(client, applied, "undo")
    run_worker(container, once=True)
    assert get(client, batch)["counts"]["conflict"] == 1
    assert client.get(f"/api/assets/{aid}/organization").json()["note"] == "keep newer edit"


def test_acceptance_survives_expiry_and_generic_job_controls_cannot_bypass(
    container, client, source, monkeypatch
):
    selection = ready(container, client, source)
    batch, body = accept(
        client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None}, key="ttl"
    )
    import pvi_core.assets.application.selections as module

    monkeypatch.setattr(module.time, "time", lambda: selection["expires_at"] + 1)
    assert post(client, "/api/organization-batches", body, key="ttl", status=202) == batch
    assert detail(client, selection)["usage"]["batch_id"] == batch["batch_id"]
    for action in ("cancel", "retry"):
        assert (
            client.post(
                f"/api/jobs/{batch['job_id']}/{action}", json={}, headers={"Idempotency-Key": action}
            ).status_code
            == 409
        )
    control(client, batch, "cancel")
    control(client, get(client, batch), "retry")
    run_worker(container, once=True)
    assert get(client, batch)["counts"]["success"] == 1


@pytest.mark.parametrize(
    "command",
    [
        {"operation": "SET_FAVORITE", "favorite": 1, "note": None},
        {"operation": "SET_FAVORITE", "favorite": True, "note": "unexpected"},
        {"operation": "CLEAR_NOTE", "favorite": None, "note": "unexpected"},
        {"operation": "REPLACE_NOTE", "favorite": None, "note": "x" * 4001},
    ],
)
def test_invalid_commands_never_consume_selection(container, client, source, command):
    selection = ready(container, client, source)
    response = client.post(
        "/api/organization-batches",
        json={
            "batch_schema_version": 1,
            "selection_id": selection["selection_id"],
            "snapshot_checksum": selection["snapshot_checksum"],
            "expected_selection_revision": selection["revision"],
            "command": command,
        },
        headers={"Idempotency-Key": "invalid"},
    )
    assert response.status_code == 422
    assert detail(client, selection)["usage"] is None
    assert client.get("/api/organization-batches").json()["items"] == []


def test_batch_checkpoints_renew_lease_without_background_heartbeat(container, client, source, monkeypatch):
    selection = two(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None})
    import pvi_core.jobs.adapters.repository as module

    real_time = module.time.time
    clock = [real_time()]
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    job = container.jobs.claim("no-heartbeat")
    original = container.organization_batches.records.item

    def slow_item(tx, data):
        original(tx, data)
        clock[0] += container.jobs.lease_seconds * 0.6

    monkeypatch.setattr(container.organization_batches.records, "item", slow_item)
    container.organization_batches.run(job, threading.Event())
    final = get(client, batch)
    assert final["state"] == "SUCCEEDED" and final["counts"]["success"] == 2
