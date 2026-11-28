"""Batch mutation receipts reuse one verified album history within the writer."""

import json

import pytest
from sqlalchemy import text
from test_annotations_api import post
from test_manual_albums_contract import accept, album, batch_control, pool, select

from pvi_core.kernel.tag_types import canonical, checksum


@pytest.fixture(autouse=True)
def enable_manual_module(container):
    container.settings.modules.collections = True


def create_body(value, selection):
    return {
        "member_batch_schema_version": 1,
        "album_id": value["album_id"],
        "expected_album_revision": value["revision"],
        "selection_id": selection["selection_id"],
        "snapshot_checksum": selection["snapshot_checksum"],
        "expected_selection_revision": selection["revision"],
        "operation": "ADD",
    }


def control_body(batch):
    return {
        "expected_revision": batch["revision"],
        "expected_attempt_id": batch["latest_attempt_id"],
        "expected_album_revision": batch["current_album_revision"],
    }


def test_create_cancel_retry_each_replays_album_history_once(container, client, source, monkeypatch):
    pool(container, client, source, 1)
    value = album(client)
    selection = select(container, client)
    original = container.manual_albums.records.history
    calls = []

    def count(tx, identity):
        calls.append(identity)
        return original(tx, identity)

    monkeypatch.setattr(container.manual_albums.records, "history", count)
    batch = post(client, "/api/manual-member-batches", create_body(value, selection), status=202)
    assert calls == [value["album_id"]]
    route = "/api/manual-member-batches/" + batch["batch_id"]
    for action in ("cancel", "retry"):
        calls.clear()
        batch = post(client, route + "/" + action, control_body(batch))
        assert calls == [value["album_id"]]
    calls.clear()
    assert client.get(route).status_code == 200
    assert client.get(route).status_code == 200
    assert calls == [value["album_id"], value["album_id"]]


def corrupt_attempt(tx, attempt_id):
    trigger = tx.connection.execute(
        text("SELECT sql FROM sqlite_master WHERE name='immutable_manual_member_attempts'")
    ).scalar_one()
    tx.connection.execute(text("DROP TRIGGER immutable_manual_member_attempts"))
    data = json.loads(
        tx.connection.execute(
            text("SELECT targets_json FROM manual_member_attempts WHERE attempt_id=:i"), {"i": attempt_id}
        ).scalar_one()
    )
    data["targets"][0]["asset_id"] = "outside-fixed-selection"
    tx.connection.execute(
        text("UPDATE manual_member_attempts SET targets_json=:d,checksum=:h WHERE attempt_id=:i"),
        {"i": attempt_id, "d": canonical(data), "h": checksum(data)},
    )
    tx.connection.execute(text(trigger))


@pytest.mark.parametrize("action", ["create", "cancel", "retry"])
def test_post_mutation_bad_attempt_rolls_back_before_receipt(container, client, source, monkeypatch, action):
    pool(container, client, source, 1)
    value = album(client)
    selection = select(container, client)
    if action == "create":
        body, route = create_body(value, selection), "/api/manual-member-batches"
        expected_attempts = 0
    else:
        batch = accept(client, value, selection)
        if action == "retry":
            batch = batch_control(client, batch, "cancel")
        body = control_body(batch)
        route = "/api/manual-member-batches/" + batch["batch_id"] + "/" + action
        expected_attempts = 1
    if action == "cancel":
        original = container.jobs.cancel

        def fail(tx, jid):
            result = original(tx, jid)
            aid = tx.connection.execute(
                text("SELECT attempt_id FROM manual_member_attempts WHERE job_id=:j"), {"j": jid}
            ).scalar_one()
            corrupt_attempt(tx, aid)
            return result

        monkeypatch.setattr(container.jobs, "cancel", fail)
    else:
        original = container.manual_member_batches.records.attempt

        def fail(tx, data, *args):
            result = original(tx, data, *args)
            corrupt_attempt(tx, data["attempt_id"])
            return result

        monkeypatch.setattr(container.manual_member_batches.records, "attempt", fail)
    response = client.post(route, json=body, headers={"Idempotency-Key": "bad-post-attempt"})
    assert response.status_code == 409 and response.json()["error"]["code"] == "MEMBER_BATCH_CORRUPT"
    with container.store.read() as tx:
        assert (
            tx.connection.execute(text("SELECT count(*) FROM manual_member_attempts")).scalar_one()
            == expected_attempts
        )
        assert (
            tx.connection.execute(
                text("SELECT count(*) FROM jobs WHERE kind='collections.manual_members'")
            ).scalar_one()
            == expected_attempts
        )
        assert (
            tx.connection.execute(text("SELECT count(*) FROM asset_selection_usage")).scalar_one()
            == expected_attempts
        )
        assert (
            tx.connection.execute(
                text("SELECT count(*) FROM operation_receipts WHERE key='bad-post-attempt'")
            ).scalar_one()
            == 0
        )
    if action != "create":
        current = client.get("/api/manual-member-batches/" + batch["batch_id"]).json()
        assert current["revision"] == batch["revision"] and current["state"] == batch["state"]
