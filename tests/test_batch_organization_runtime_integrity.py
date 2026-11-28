"""Rehashed corruption must be rejected before batch execution or control."""

import json
import sqlite3

import pytest
from test_batch_organization_backup import seeded_batch

from pvi_core.kernel.tag_types import canonical, checksum
from services.worker.main import run_worker


def rewrite(db, table, data, trigger):
    statement = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (trigger,)).fetchone()[0]
    db.execute("DROP TRIGGER " + trigger)
    db.execute("UPDATE " + table + " SET data_json=?,checksum=?", (canonical(data), checksum(data)))
    db.execute(statement)


@pytest.mark.parametrize(
    "damage",
    [
        "attempt_batch",
        "attempt_identity",
        "outside_targets",
        "target_ordinal",
        "job_bool",
        "job_list",
        "usage_digest",
        "accepted_cancel",
        "accepted_revision",
        "result_columns",
        "result_batch",
        "result_event",
    ],
)
def test_runtime_rejects_rehashed_foreign_graph_without_further_writes(container, client, source, damage):
    successful = damage.startswith("result")
    seeded_batch(container, client, source, success=successful)
    with sqlite3.connect(container.store.path) as db:
        count = db.execute("SELECT count(*) FROM asset_organization_events").fetchone()[0]
        if damage.startswith("attempt") or damage in {"outside_targets", "target_ordinal"}:
            data = json.loads(db.execute("SELECT data_json FROM organization_attempts").fetchone()[0])
            if damage == "attempt_batch":
                data["batch_id"] = "another-batch"
            elif damage == "attempt_identity":
                data["attempt_id"] = "another-attempt"
            elif damage == "outside_targets":
                data["targets"][0]["asset_id"] = "another-asset"
            else:
                data["targets"][0]["ordinal"] = 1
            rewrite(db, "organization_attempts", data, "immutable_organization_attempts")
        elif damage.startswith("job"):
            payload = (
                {"payload_version": True, "batch_id": "batch", "attempt_id": "attempt"}
                if damage == "job_bool"
                else []
            )
            db.execute(
                "UPDATE jobs SET payload_json=? WHERE kind='assets.organization_batch'",
                (json.dumps(payload),),
            )
        elif damage == "accepted_cancel":
            db.execute("UPDATE asset_selections SET cancel_requested=1")
        elif damage == "accepted_revision":
            db.execute("UPDATE asset_selections SET revision=revision+1")
        elif damage == "usage_digest":
            sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='immutable_asset_selection_usage'"
            ).fetchone()[0]
            db.execute("DROP TRIGGER immutable_asset_selection_usage")
            db.execute("UPDATE asset_selection_usage SET snapshot_checksum='wrong'")
            db.execute(sql)
        elif damage == "result_columns":
            sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='immutable_organization_batch_items'"
            ).fetchone()[0]
            db.execute("DROP TRIGGER immutable_organization_batch_items")
            db.execute("UPDATE organization_batch_items SET outcome='NO_CHANGE',event_id=NULL")
            db.execute(sql)
        else:
            data = json.loads(db.execute("SELECT data_json FROM organization_batch_items").fetchone()[0])
            data["batch_id" if damage == "result_batch" else "event_id"] = "another-owner"
            rewrite(db, "organization_batch_items", data, "immutable_organization_batch_items")
    route = "/api/organization-batches/batch"
    response = client.get(route)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ORGANIZATION_BATCH_CORRUPT"
    control = client.post(
        route + "/cancel",
        json={"expected_revision": 1, "expected_attempt_id": "attempt"},
        headers={"Idempotency-Key": "corrupt-control"},
    )
    assert control.status_code == 409
    if not successful and damage != "job_list":
        # Job-list decode corruption is already rejected by jobs.claim, before
        # dispatch; all other shapes reach the guarded batch worker itself.
        run_worker(container, once=True)
    with sqlite3.connect(container.store.path) as db:
        assert db.execute("SELECT count(*) FROM asset_organization_events").fetchone()[0] == count
        assert db.execute("SELECT count(*) FROM organization_batch_items").fetchone()[0] == int(successful)


def test_runtime_rejects_retry_that_reintroduces_successful_asset(container, client, source):
    seeded_batch(container, client, source, success=True)
    with container.store.write() as tx:
        records = container.organization_batches.records
        original = records.attempts(tx, "batch")[0]
        job = container.jobs.submit_organization(tx, "batch", "retry")
        data = dict(original["data"], attempt_id="retry")
        records.attempt(tx, data, job["job_id"], 2, "attempt")
    response = client.get("/api/organization-batches/batch")
    assert response.status_code == 409 and response.json()["error"]["code"] == "ORGANIZATION_BATCH_CORRUPT"
    run_worker(container, once=True)
    with sqlite3.connect(container.store.path) as db:
        assert db.execute("SELECT count(*) FROM asset_organization_events").fetchone()[0] == 1
