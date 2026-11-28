import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from test_organization_batches import accept, get, ready

from pvi_core.kernel.types import uid


@pytest.mark.parametrize("bound_claimed", [False, True])
def test_orphan_job_cannot_write_results_for_another_jobs_attempt(container, client, source, bound_claimed):
    selection = ready(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None})
    with container.store.read() as tx:
        bound = container.jobs.get(tx, batch["job_id"])
    if bound_claimed:
        bound = container.jobs.claim("bound-worker")
    orphan_id = uid()
    with container.store.write() as tx:
        tx.connection.execute(
            text(
                "INSERT INTO jobs(job_id,kind,payload_json,state,created_at,updated_at) VALUES(:i,'assets.organization_batch',:p,'QUEUED',:t,:t)"
            ),
            {"i": orphan_id, "p": json.dumps(bound["payload"]), "t": "2000-01-01T00:00:00+00:00"},
        )
    orphan = container.jobs.claim("orphan-worker")
    assert orphan["job_id"] == orphan_id
    container.organization_batches.run(orphan, threading.Event())
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 0
        assert tx.connection.execute(text("SELECT count(*) FROM organization_batch_items")).scalar() == 0
        assert container.jobs.get(tx, orphan_id)["state"] == "FAILED"
    if not bound_claimed:
        bound = container.jobs.claim("bound-worker")
    container.organization_batches.run(bound, threading.Event())
    assert get(client, batch)["counts"]["success"] == 1


@pytest.mark.parametrize("point", ["item", "checkpoint", "renew_lease"])
def test_late_item_transaction_failure_rolls_back_fact_result_and_progress(
    container, client, source, monkeypatch, point
):
    from test_organization_batches import control

    from services.worker.main import run_worker

    selection = ready(container, client, source)
    batch, _ = accept(
        client, selection, {"operation": "REPLACE_NOTE", "favorite": None, "note": "private note"}
    )
    owner = container.organization_batches.records if point == "item" else container.jobs
    original = getattr(owner, point)

    def fail_after_write(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("private exception body")

    monkeypatch.setattr(owner, point, fail_after_write)
    run_worker(container, once=True)
    failed = get(client, batch)
    assert failed["state"] == "FAILED" and failed["counts"]["unprocessed"] == 1
    assert "private" not in str(failed)
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 0
        assert tx.connection.execute(text("SELECT count(*) FROM organization_batch_items")).scalar() == 0
        assert container.jobs.get(tx, batch["job_id"])["checkpoint"] == {}
    monkeypatch.setattr(owner, point, original)
    control(client, failed, "retry")
    run_worker(container, once=True)
    assert get(client, batch)["counts"]["success"] == 1
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 1


def test_lease_takeover_rejects_old_worker_without_duplicate_event(container, client, source):
    selection = ready(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None})
    old = container.jobs.claim("old")
    container.store.begin_epoch()
    new = container.jobs.claim("new")
    assert new["job_id"] == old["job_id"] and new["lease_token"] != old["lease_token"]
    container.organization_batches.run(old, threading.Event())
    assert get(client, batch)["counts"]["success"] == 0
    container.organization_batches.run(new, threading.Event())
    container.organization_batches.run(old, threading.Event())
    assert get(client, batch)["counts"]["success"] == 1
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 1


def test_simultaneous_keys_accept_one_snapshot_only(container, client, source):
    selection = ready(container, client, source)
    body = {
        "batch_schema_version": 1,
        "selection_id": selection["selection_id"],
        "snapshot_checksum": selection["snapshot_checksum"],
        "expected_selection_revision": selection["revision"],
        "command": {"operation": "SET_FAVORITE", "favorite": True, "note": None},
    }
    barrier = threading.Barrier(2)

    def submit(key):
        barrier.wait(timeout=10)
        return client.post("/api/organization-batches", json=body, headers={"Idempotency-Key": key})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, ["tab-a", "tab-b"]))
    assert sorted(r.status_code for r in responses) == [202, 409]
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_usage")).scalar() == 1
        assert tx.connection.execute(text("SELECT count(*) FROM organization_batches")).scalar() == 1
        assert container.store.revision(tx, "asset_user") == 0


def test_exhausted_lease_keeps_same_control_revision_and_recovers_only_remaining(
    container, client, source, monkeypatch
):
    from test_organization_batches import control, two

    from services.worker.main import run_worker

    selection = two(container, client, source)
    batch, _ = accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True, "note": None})
    stop = threading.Event()
    original = container.organization_batches.records.item

    def interrupt_after_item(tx, data):
        original(tx, data)
        stop.set()

    monkeypatch.setattr(container.organization_batches.records, "item", interrupt_after_item)
    job = container.jobs.claim("exhausted")
    container.organization_batches.run(job, stop)
    monkeypatch.setattr(container.organization_batches.records, "item", original)
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE jobs SET attempts=:n,lease_until=0 WHERE job_id=:j"),
            {"n": container.jobs.max_attempts, "j": job["job_id"]},
        )
    run_worker(container, once=True)
    failed = get(client, batch)
    assert failed["state"] == "FAILED" and failed["revision"] == batch["revision"]
    assert failed["counts"]["success"] == failed["counts"]["unprocessed"] == 1
    items = client.get(f"/api/organization-batches/{batch['batch_id']}/items").json()["items"]
    assert sorted(i["outcome"] for i in items) == ["SUCCESS", "UNPROCESSED"]
    control(client, failed, "retry")
    run_worker(container, once=True)
    final = get(client, batch)
    assert final["state"] == "SUCCEEDED" and final["counts"]["success"] == 2
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 2
