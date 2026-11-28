"""Backfill accepts only an explicit frozen selection, never a live query."""

import json

import pytest
from PIL import Image
from sqlalchemy import text
from test_fixed_selections import detail, prepare
from test_local_browse import setup

from pvi_core.bootstrap.container import build
from pvi_core.platform.adapters.maintenance import backup, restore
from services.worker.main import run_worker

PATH = "/api/browse/renditions/backfill"


def frozen(c, api, source):
    Image.new("RGB", (24, 19), "red").save(source / "red.png")
    setup(c, api, source)
    value, _ = prepare(api)
    run_worker(c, once=True)
    value = detail(api, value)
    return dict(
        selection_id=value["selection_id"],
        expected_revision=value["revision"],
        snapshot_checksum=value["snapshot_checksum"],
        recipe_id="fit2560",
    )


def submit(api, body, key="backfill", expected=202):
    response = api.post(PATH, json=body, headers={"Idempotency-Key": key})
    assert response.status_code == expected, response.text
    return response.json()


def test_backfill_fixed_members_receipt_and_resume(container, client, source):
    body = frozen(container, client, source)
    accepted = submit(client, body)
    assert submit(client, body) == accepted
    assert submit(client, body, "second-tab")["job_id"] == accepted["job_id"]
    with container.store.read() as tx:
        snapshot = container.selections.selection_snapshot(tx, body["selection_id"])
    # Lease recovery keeps the exact accepted list and frozen payload.
    job = container.jobs.claim("dead-backfill-worker")
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE jobs SET lease_until=0 WHERE job_id=:j"), {"j": job["job_id"]})
    run_worker(container, once=True)
    state = client.get("/api/jobs/" + accepted["job_id"]).json()
    assert state["state"] == "SUCCEEDED"
    assert state["checkpoint"]["processed"] == 2
    with container.store.read() as tx:
        live = container.jobs.get(tx, job["job_id"])
        assert live["payload"] == job["payload"] and live["attempts"] == 2
        assert set(
            tx.connection.execute(
                text("SELECT item_key FROM job_items WHERE job_id=:j"), {"j": job["job_id"]}
            ).scalars()
        ) == {i["asset_id"] for i in snapshot["items"]}
    assert submit(client, body) == accepted


def test_backfill_partial_copy_failure_cancel_retry_and_backup(container, client, source, tmp_path):
    body = frozen(container, client, source)
    accepted = submit(client, body)
    package = tmp_path / "package"
    backup(container.store, container.settings.data_dir, package)
    manifest = json.loads((package / "manifest.json").read_text())
    assert manifest["format_version"] == 3
    assert "asset-rendition-backfill-v1" in manifest["schema"]["required_formats"]["asset_rendition_job"]
    restored = tmp_path / "restored"
    restore(package, restored)
    c = build(container.settings.model_copy(update={"data_dir": restored}))
    try:
        c.store.begin_epoch()
        run_worker(c, once=True)
        with c.store.read() as tx:
            assert c.jobs.get(tx, accepted["job_id"])["state"] == "SUCCEEDED"
    finally:
        c.store.engine.dispose()
    (source / "red.png").write_bytes(b"changed")
    run_worker(container, once=True)
    state = client.get("/api/jobs/" + accepted["job_id"]).json()
    assert state["state"] == "PARTIAL" and state["checkpoint"]["failed"] == 1
    retry = client.post(
        f"/api/jobs/{accepted['job_id']}/retry", json={}, headers={"Idempotency-Key": "retry-backfill"}
    )
    assert retry.status_code == 202, retry.text
    job_id = retry.json()["job_id"]
    assert (
        client.post(
            f"/api/jobs/{job_id}/cancel", json={}, headers={"Idempotency-Key": "cancel-backfill"}
        ).status_code
        == 200
    )
    assert client.get(f"/api/jobs/{job_id}").json()["state"] == "CANCELLED"


@pytest.mark.parametrize(
    "field,value",
    [
        ("expected_revision", True),
        ("expected_revision", "1"),
        ("snapshot_checksum", "bad"),
        ("recipe_id", "original"),
        ("query", {}),
    ],
)
def test_backfill_strict_rejects_unfrozen_inputs(client, field, value):
    body = dict(selection_id="missing", expected_revision=1, snapshot_checksum="0" * 64, recipe_id="fit1600")
    body[field] = value
    submit(client, body, expected=422)


def test_backfill_bad_snapshot_no_job_and_backup_refusal(container, client, source, tmp_path):
    from pvi_core.kernel.types import PVIError

    body = frozen(container, client, source)
    with container.store.read() as tx:
        count = tx.connection.execute(text("SELECT count(*) FROM jobs")).scalar()
    submit(client, body | {"snapshot_checksum": "0" * 64}, expected=409)
    submit(client, body | {"expected_revision": body["expected_revision"] + 1}, expected=409)
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM jobs")).scalar() == count
    accepted = submit(client, body)
    with container.store.write() as tx:
        job = container.jobs.get(tx, accepted["job_id"])
        job["payload"]["snapshot_checksum"] = "0" * 64
        tx.connection.execute(
            text("UPDATE jobs SET payload_json=:p WHERE job_id=:j"),
            {"p": json.dumps(job["payload"]), "j": accepted["job_id"]},
        )
    with pytest.raises(PVIError) as error:
        backup(container.store, container.settings.data_dir, tmp_path / "corrupt-backfill")
    assert error.value.code == "BACKUP_INCOMPATIBLE"
