"""SQL/job recovery and ownership faults bound to the B2.3 contract."""

import threading

import pytest
from sqlalchemy import text
from test_annotations_api import post
from test_manual_albums_contract import (
    accept,
    album,
    album_get,
    batch_control,
    batch_get,
    filled,
    member_select,
    members,
    pool,
    select,
)

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.types import PVIError
from services.worker.main import run_worker


def stop_after_first(c, monkeypatch, stop):
    original = c.jobs.checkpoint

    def checkpoint(tx, job_id, token, data):
        original(tx, job_id, token, data)
        if data.get("stage") in {"ADD", "REMOVE"}:
            stop.set()

    monkeypatch.setattr(c.jobs, "checkpoint", checkpoint)
    return original


def test_f01_claim_failure_rolls_back_usage_batch_and_job(container, client, source, monkeypatch):
    pool(container, client, source)
    value = album(client)
    selection = select(container, client)
    original = container.selections.claim_selection

    def fail(*args):
        original(*args)
        raise PVIError("SYNTHETIC_FAILURE", "synthetic claim failure", 409)

    monkeypatch.setattr(container.selections, "claim_selection", fail)
    assert accept(client, value, selection, status=409)["error"]["code"] == "SYNTHETIC_FAILURE"
    with container.store.read() as tx:
        for table in ("asset_selection_usage", "manual_member_batches", "manual_member_attempts"):
            assert tx.connection.execute(text("SELECT count(*) FROM " + table)).scalar_one() == 0
        assert (
            tx.connection.execute(
                text("SELECT count(*) FROM jobs WHERE kind='collections.manual_members'")
            ).scalar_one()
            == 0
        )
    assert album_get(client, value)["revision"] == 1


@pytest.mark.parametrize("point", ["event", "result", "checkpoint"])
def test_f02_atomic_item_fault_never_leaves_orphan_member(container, client, source, monkeypatch, point):
    pool(container, client, source, 1)
    value = album(client)
    batch = accept(client, value, select(container, client))
    owner, method = (
        (container.manual_albums.records, "append")
        if point == "event"
        else (container.manual_member_batches.records, "result")
        if point == "result"
        else (container.jobs, "checkpoint")
    )
    original = getattr(owner, method)

    def failed(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("synthetic item interruption")

    monkeypatch.setattr(owner, method, failed)
    run_worker(container, once=True)
    current = batch_get(client, batch)
    assert current["state"] == "FAILED" and current["counts"]["success"] == 0
    assert album_get(client, value)["member_count"] == 0
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM manual_album_events")).scalar_one() == 1
    monkeypatch.setattr(owner, method, original)
    batch_control(client, batch, "retry")
    run_worker(container, once=True)
    assert batch_get(client, batch)["counts"]["success"] == 1


def test_f03_mid_item_boundary_backup_resume_without_duplicates(
    container, client, source, tmp_path, monkeypatch
):
    pool(container, client, source)
    value = album(client)
    batch = accept(client, value, select(container, client))
    stop = threading.Event()
    stop_after_first(container, monkeypatch, stop)
    run_worker(container, stopping=stop, once=True)
    assert batch_get(client, batch)["counts"]["success"] == 1
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(container.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    try:
        restored.store.begin_epoch()
        run_worker(restored, once=True)
        with restored.store.read() as tx:
            assert restored.manual_member_batches.get(tx, batch["batch_id"])["counts"]["success"] == 2
            assert tx.connection.execute(text("SELECT count(*) FROM manual_album_events")).scalar_one() == 3
            assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_usage")).scalar_one() == 1
    finally:
        restored.store.engine.dispose()


def test_f04_old_worker_token_cannot_write_after_epoch_recovery(container, client, source):
    pool(container, client, source, 1)
    value = album(client)
    batch = accept(client, value, select(container, client))
    old = container.jobs.claim("old-worker")
    container.store.begin_epoch()
    new = container.jobs.claim("new-worker")
    container.manual_member_batches.run(old, threading.Event())
    assert album_get(client, value)["member_count"] == 0
    container.manual_member_batches.run(new, threading.Event())
    assert batch_get(client, batch)["counts"]["success"] == 1


def test_b23_06_07_f07_cancel_then_remove_success_then_retry_does_not_add_it_back(
    container, client, source, monkeypatch
):
    pool(container, client, source)
    value = album(client)
    batch = accept(client, value, select(container, client))
    original = container.jobs.checkpoint
    cancelled = []

    def cancel(tx, jid, token, data):
        original(tx, jid, token, data)
        if not cancelled and data.get("stage") == "ADD":
            cancelled.append(True)
            current = container.manual_member_batches.get(tx, batch["batch_id"])
            container.manual_member_batches.control(
                tx,
                batch["batch_id"],
                "cancel",
                {
                    "expected_revision": current["revision"],
                    "expected_attempt_id": current["latest_attempt_id"],
                    "expected_album_revision": 1,
                },
            )

    monkeypatch.setattr(container.jobs, "checkpoint", cancel)
    run_worker(container, once=True)
    monkeypatch.setattr(container.jobs, "checkpoint", original)
    current = batch_get(client, batch)
    assert (
        current["state"] == "CANCELLED"
        and current["counts"]["success"] == 1
        and current["counts"]["unprocessed"] == 1
    )
    successful = members(client, value)["items"][0]["asset_id"]
    removal = accept(client, value, member_select(container, client, value, [successful]), "REMOVE")
    run_worker(container, once=True)
    assert batch_get(client, removal)["counts"]["success"] == 1
    batch_control(client, batch, "retry")
    run_worker(container, once=True)
    assert batch_get(client, batch)["counts"]["success"] == 2
    assert successful not in [m["asset_id"] for m in members(client, value)["items"]]
    assert album_get(client, value)["member_count"] == 1


def test_b23_14_f08_disabled_queued_reconcile_releases_lock_and_retry_is_explicit(container, client, source):
    pool(container, client, source)
    value = album(client)
    batch = accept(client, value, select(container, client))
    container.settings.modules.collections = False
    disabled = album_get(client, value)
    assert disabled["counts_status"] == "DISABLED" and disabled["active_batch_id"] is None
    result = batch_get(client, batch)
    assert result["state"] == "CANCELLED" and result["error"]["code"] == "MODULE_DISABLED"
    assert not result["available_actions"]["retry"]["allowed"]
    container.settings.modules.collections = True
    assert album_get(client, value)["member_count"] == 0
    batch_control(client, batch, "retry")
    run_worker(container, once=True)
    assert batch_get(client, batch)["counts"]["success"] == 2


def test_f11_visibility_revision_invalidates_cursor_without_deleting_members(container, client, source):
    value, ids = filled(container, client, source, 3)
    page = members(client, value, limit=1)
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:i"), {"i": ids[0]})
        container.store.bump(tx)
    response = client.get(
        "/api/manual-albums/" + value["album_id"] + "/members",
        params={"visibility": "ALL_IDENTITIES", "limit": 1, "cursor": page["next_cursor"]},
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "CURSOR_STALE"
    assert album_get(client, value)["member_count"] == 3


@pytest.fixture(autouse=True)
def enable_manual_module(container):
    container.settings.modules.collections = True


@pytest.mark.parametrize("first_owner", ["organization", "manual"])
def test_f05_two_owners_cannot_claim_same_selection(container, client, source, first_owner):
    from test_organization_batches import accept as organization_accept

    pool(container, client, source, 1)
    value = album(client)
    selection = select(container, client)
    if first_owner == "organization":
        organization_accept(client, selection, {"operation": "SET_FAVORITE", "favorite": True})
        assert accept(client, value, selection, status=409)["error"]["code"] == "SELECTION_ALREADY_ACCEPTED"
    else:
        accept(client, value, selection)
        body = {
            "batch_schema_version": 1,
            "selection_id": selection["selection_id"],
            "snapshot_checksum": selection["snapshot_checksum"],
            "expected_selection_revision": selection["revision"],
            "command": {"operation": "SET_FAVORITE", "favorite": True},
        }
        assert (
            post(client, "/api/organization-batches", body, status=409)["error"]["code"]
            == "SELECTION_ALREADY_ACCEPTED"
        )
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_usage")).scalar_one() == 1
        assert tx.connection.execute(text("SELECT count(*) FROM manual_member_batches")).scalar_one() == int(
            first_owner == "manual"
        )


def test_f06_same_album_rejects_second_batch_without_usage_leak(container, client, source):
    pool(container, client, source, 1)
    value = album(client)
    first, second = select(container, client), select(container, client)
    accept(client, value, first)
    response = accept(client, value, second, status=409)
    assert response["error"]["code"] == "ALBUM_BUSY"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_usage")).scalar_one() == 1
        assert container.selections.get(tx, second["selection_id"])["usage"] is None


def test_f08_running_module_disable_keeps_committed_item_and_resumes_explicitly(
    container, client, source, monkeypatch
):
    pool(container, client, source)
    value = album(client)
    batch = accept(client, value, select(container, client))
    original = container.jobs.checkpoint

    def disable(tx, jid, token, data):
        original(tx, jid, token, data)
        if data.get("stage") == "ADD":
            container.settings.modules.collections = False

    monkeypatch.setattr(container.jobs, "checkpoint", disable)
    run_worker(container, once=True)
    monkeypatch.setattr(container.jobs, "checkpoint", original)
    current = batch_get(client, batch)
    assert (
        current["state"] == "CANCELLED"
        and current["error"]["code"] == "MODULE_DISABLED"
        and current["counts"]["success"] == 1
    )
    container.settings.modules.collections = True
    batch_control(client, batch, "retry")
    run_worker(container, once=True)
    assert batch_get(client, batch)["counts"]["success"] == 2


def test_v2_cross_album_and_current_page_binding(container, client, source):
    from test_fixed_selections import detail

    value, ids = filled(container, client, source, 3)
    other = album(client, "other")
    selected = member_select(container, client, value, [ids[0]])
    assert (
        accept(client, other, selected, "REMOVE", status=422)["error"]["code"] == "SELECTION_PURPOSE_MISMATCH"
    )
    page = members(client, value, limit=1)
    next_page = members(client, value, limit=1, cursor=page["next_cursor"])
    current = album_get(client, value)
    wrong = post(
        client,
        "/api/manual-albums/" + value["album_id"] + "/member-selection",
        {
            "selection_schema_version": 2,
            "expected_revision": current["revision"],
            "scope": "CURRENT_PAGE",
            "visibility": "ALL_IDENTITIES",
            "asset_ids": [page["items"][0]["asset_id"]],
            "page_cursor": page["next_cursor"],
            "page_limit": 1,
            "expected_store_id": page["store_id"],
            "expected_catalog_revision": page["catalog_revision"],
        },
        status=202,
    )
    run_worker(container, once=True)
    failed = detail(client, wrong)
    assert failed["state"] == "FAILED" and failed["error"]["code"] == "SELECTION_PAGE_MISMATCH"
    valid = member_select(
        container,
        client,
        value,
        [next_page["items"][0]["asset_id"]],
        scope="CURRENT_PAGE",
        page_cursor=page["next_cursor"],
        page_limit=1,
    )
    assert valid["item_count"] == 1
