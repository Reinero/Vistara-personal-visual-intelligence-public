import hashlib
import json
import sqlite3
import threading

import pytest
from PIL import Image
from sqlalchemy import text
from test_annotations_api import post
from test_local_browse import browse, setup

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError
from services.worker.main import run_worker


def prepare(api, scope="ALL_MATCHING", query=None, ids=None, page=None, key=None):
    query = query or {}
    found = page or browse(api, **query)
    body = {
        "selection_schema_version": 1,
        "scope": scope,
        "query": query,
        "asset_ids": ids
        if ids is not None
        else [a["asset_id"] for a in found["items"]]
        if scope != "ALL_MATCHING"
        else [],
        "expected_store_id": found["store_id"],
        "expected_catalog_revision": found["catalog"],
        "expected_asset_user_revision": found["asset_user"],
    }
    if scope == "CURRENT_PAGE":
        body.update(page_limit=1, page_cursor=found.get("used_cursor"))
    return post(api, "/api/asset-selections", body, key=key, status=202), body


def detail(api, selection):
    return api.get("/api/asset-selections/" + selection["selection_id"]).json()


@pytest.mark.parametrize("scope", ["ALL_MATCHING", "EXPLICIT_IDS", "CURRENT_PAGE"])
def test_fixed_selection_modes_and_readonly_anchors(container, client, source, monkeypatch, scope):
    Image.new("RGB", (25, 25), "red").save(source / "red.png")
    (source / "duplicate.png").write_bytes((source / "blue.png").read_bytes())
    setup(container, client, source)
    monkeypatch.setattr(container.assets, "original", lambda *a: pytest.fail("no original read"))
    monkeypatch.setattr(container.assets, "walk", lambda *a: pytest.fail("no directory discovery"))
    page = browse(client, limit=1) if scope == "CURRENT_PAGE" else None
    selection, body = prepare(client, scope, page=page, key="once")
    assert post(client, "/api/asset-selections", body, key="once", status=202) == selection
    run_worker(container, once=True)
    ready = detail(client, selection)
    assert ready["state"] == "READY" and ready["item_count"] == (1 if scope == "CURRENT_PAGE" else 2)
    assert ready["available_actions"]["execute"]["allowed"]  # B2.2 opens one-shot acceptance.
    items = client.get(f"/api/asset-selections/{selection['selection_id']}/items").json()["items"]
    assert all(i["eligibility"] == "AVAILABLE" and i["organization_revision"] == 0 for i in items)
    with container.store.read() as tx:
        assert container.store.revision(tx, "asset_user") == 0
        assert tx.connection.execute(text("SELECT count(*) FROM retrieval_consumptions")).scalar() == 0


def test_current_page_cursor_and_order_are_verified(container, client, source):
    Image.new("RGB", (25, 25), "red").save(source / "red.png")
    setup(container, client, source)
    first = browse(client, limit=1)
    second = browse(client, limit=1, cursor=first["next_cursor"])
    second["used_cursor"] = first["next_cursor"]
    selection, _ = prepare(client, "CURRENT_PAGE", page=second)
    run_worker(container, once=True)
    assert detail(client, selection)["state"] == "READY"
    wrong, _ = prepare(client, "CURRENT_PAGE", page=first, ids=[second["items"][0]["asset_id"]])
    run_worker(container, once=True)
    assert detail(client, wrong)["error"]["code"] == "SELECTION_PAGE_MISMATCH"


@pytest.mark.parametrize("change", ["store", "watermark", "duplicate"])
def test_reject_bad_context_before_enqueue(container, client, source, change):
    setup(container, client, source)
    good, body = prepare(client, "EXPLICIT_IDS")
    if change == "store":
        body["expected_store_id"] = "another-data-dir"
    elif change == "watermark":
        body["expected_asset_user_revision"] += 1
    else:
        body["asset_ids"] *= 2
    r = client.post("/api/asset-selections", json=body, headers={"Idempotency-Key": "invalid"})
    assert r.status_code == (422 if change == "duplicate" else 409)
    assert len(client.get("/api/asset-selections").json()["items"]) == 1


def test_stale_between_enqueue_and_publish_never_creates_snapshot(container, client, source):
    setup(container, client, source)
    selection, _ = prepare(client)
    aid = browse(client)["items"][0]["asset_id"]
    post(
        client,
        f"/api/assets/{aid}/organization",
        {"expected_revision": 0, "favorite": True, "note": "new fact"},
    )
    run_worker(container, once=True)
    assert detail(client, selection)["error"]["code"] == "SELECTION_STALE"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_snapshots")).scalar() == 0


def test_cancel_ready_preserves_snapshot_and_is_cas_protected(container, client, source):
    setup(container, client, source)
    queued, _ = prepare(client)
    route = f"/api/asset-selections/{queued['selection_id']}/cancel"
    post(client, route, {"expected_revision": queued["revision"]}, key="cancel-queued")
    run_worker(container, once=True)
    assert detail(client, queued)["state"] == "CANCELLED"
    other, _ = prepare(client)
    run_worker(container, once=True)
    ready = detail(client, other)
    route = f"/api/asset-selections/{other['selection_id']}/cancel"
    saved = post(client, route, {"expected_revision": ready["revision"]}, key="cancel-ready")
    assert saved["state"] == "CANCELLED" and saved["snapshot_checksum"] == ready["snapshot_checksum"]
    assert post(client, route, {"expected_revision": ready["revision"]}, key="cancel-ready") == saved
    assert (
        client.post(
            route, json={"expected_revision": ready["revision"]}, headers={"Idempotency-Key": "other-tab"}
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/jobs/{ready['job_id']}/retry", json={}, headers={"Idempotency-Key": "bypass"}
        ).status_code
        == 409
    )


def test_eligibility_changes_do_not_rewrite_or_expand_snapshot(container, client, source):
    setup(container, client, source)
    selection, _ = prepare(client)
    run_worker(container, once=True)
    ready = detail(client, selection)
    route = f"/api/asset-selections/{selection['selection_id']}/items"
    item = client.get(route).json()["items"][0]
    post(
        client,
        f"/api/assets/{item['asset_id']}/organization",
        {"expected_revision": 0, "favorite": True, "note": "private note"},
    )
    assert client.get(route).json()["items"][0]["eligibility"] == "ORGANIZATION_CHANGED"
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:a"), {"a": item["asset_id"]}
        )
        container.store.bump(tx)
    response = client.get(route)
    assert response.json()["items"][0]["eligibility"] == "HIDDEN"
    assert "private note" not in response.text and "thumbnail" not in response.text
    assert detail(client, selection)["snapshot_checksum"] == ready["snapshot_checksum"]


def test_lease_recovery_and_atomic_snapshot_failure(container, client, source, monkeypatch):
    setup(container, client, source)
    selection, _ = prepare(client)
    job = container.jobs.claim("stopping")
    stop = threading.Event()
    stop.set()
    container.selections.run(job, stop)
    assert detail(client, selection)["state"] == "PREPARING"
    container.store.begin_epoch()
    run_worker(container, once=True)
    assert detail(client, selection)["state"] == "READY"
    other, _ = prepare(client)
    original = container.selections.records.publish

    def failed(*args):
        original(*args)
        raise OSError("synthetic transaction failure")

    monkeypatch.setattr(container.selections.records, "publish", failed)
    run_worker(container, once=True)
    assert detail(client, other)["state"] == "FAILED"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_snapshots")).scalar() == 1


def test_cancel_during_freeze_discards_unpublished_data(container, client, source, monkeypatch):
    setup(container, client, source)
    selection, _ = prepare(client)
    original = container.assets.freeze_selection

    def cancel(tx, data):
        rows = original(tx, data)
        with container.store.write() as other:
            container.selections.cancel(other, selection["selection_id"], selection["revision"])
        return rows

    monkeypatch.setattr(container.assets, "freeze_selection", cancel)
    run_worker(container, once=True)
    assert detail(client, selection)["state"] == "CANCELLED"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_snapshots")).scalar() == 0


def test_expiry_and_cross_selection_cursor(container, client, source, monkeypatch):
    Image.new("RGB", (25, 25), "red").save(source / "red.png")
    setup(container, client, source)
    first, _ = prepare(client)
    run_worker(container, once=True)
    second, _ = prepare(client)
    run_worker(container, once=True)
    page = client.get(f"/api/asset-selections/{first['selection_id']}/items", params={"limit": 1}).json()
    assert page["next_cursor"]
    assert (
        client.get(
            f"/api/asset-selections/{second['selection_id']}/items", params={"cursor": page["next_cursor"]}
        ).status_code
        == 409
    )
    expiry = detail(client, first)["expires_at"]
    import pvi_core.assets.application.selections as module

    monkeypatch.setattr(module.time, "time", lambda: expiry + 1)
    assert detail(client, first)["state"] == "EXPIRED"
    assert client.get(f"/api/asset-selections/{first['selection_id']}/items").status_code == 200


def test_pending_and_ready_backup_restore(container, client, source, tmp_path):
    setup(container, client, source)
    selection, _ = prepare(client)
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "pending")
    maintenance().restore(tmp_path / "pending", tmp_path / "restored")
    restored = build(container.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    try:
        restored.store.begin_epoch()
        run_worker(restored, once=True)
        with restored.store.read() as tx:
            assert restored.selections.get(tx, selection["selection_id"])["state"] == "READY"
        maintenance().backup(restored.store, restored.settings.data_dir, tmp_path / "ready")
        maintenance().restore(tmp_path / "ready", tmp_path / "ready-restored")
    finally:
        restored.store.engine.dispose()


@pytest.mark.parametrize("damage", ["snapshot", "job", "trigger", "old_marker"])
def test_backup_rejects_damaged_selection_graph(container, client, source, tmp_path, damage):
    setup(container, client, source)
    selection, _ = prepare(client)
    run_worker(container, once=True)
    backup = tmp_path / "backup"
    maintenance().backup(container.store, container.settings.data_dir, backup)
    path = backup / "pvi.sqlite3"
    with sqlite3.connect(path) as db:
        if damage == "snapshot":
            sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='immutable_selection_snapshot'"
            ).fetchone()[0]
            db.execute("DROP TRIGGER immutable_selection_snapshot")
            data = json.loads(db.execute("SELECT data_json FROM asset_selection_snapshots").fetchone()[0])
            data["items"][0]["sha256"] = "0" * 64
            digest = checksum(data)
            db.execute(
                "UPDATE asset_selection_snapshots SET data_json=?,checksum=?", (canonical(data), digest)
            )
            job = db.execute("SELECT job_id FROM asset_selections").fetchone()[0]
            checkpoint = json.loads(
                db.execute("SELECT checkpoint_json FROM jobs WHERE job_id=?", (job,)).fetchone()[0]
            )
            checkpoint["snapshot_checksum"] = digest
            db.execute("UPDATE jobs SET checkpoint_json=? WHERE job_id=?", (json.dumps(checkpoint), job))
            db.execute(sql)
        elif damage == "job":
            db.execute(
                'UPDATE jobs SET payload_json=\'{"payload_version":1,"selection_id":"wrong"}\' WHERE kind=\'assets.selection_prepare\''
            )
        elif damage == "old_marker":
            db.execute("UPDATE alembic_version SET version_num='0021_asset_organization'")
        else:
            db.execute("DROP TRIGGER keep_selection_snapshot")
    manifest = backup / "manifest.json"
    body = json.loads(manifest.read_text())
    if damage == "old_marker":
        body["schema"] = "0021_asset_organization"
    body["files"]["pvi.sqlite3"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(body))
    with pytest.raises(PVIError) as exc:
        maintenance().restore(backup, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"


def test_runtime_rejects_corrupted_snapshot_without_a_tagging_error(container, client, source):
    setup(container, client, source)
    selection, _ = prepare(client)
    run_worker(container, once=True)
    with container.store.write() as tx:
        trigger = tx.connection.execute(
            text("SELECT sql FROM sqlite_master WHERE name='immutable_selection_snapshot'")
        ).scalar()
        tx.connection.execute(text("DROP TRIGGER immutable_selection_snapshot"))
        tx.connection.execute(text("UPDATE asset_selection_snapshots SET data_json='{}'"))
        tx.connection.execute(text(trigger))
    response = client.get("/api/asset-selections/" + selection["selection_id"])
    assert response.status_code == 409 and response.json()["error"]["code"] == "SELECTION_CORRUPT"


def test_selection_sql_failure_does_not_expose_private_query(container, client, source):
    from sqlalchemy.exc import IntegrityError

    setup(container, client, source)
    selection, body = prepare(client, query={"path_text": "PRIVATE_QUERY_DO_NOT_LOG"})
    with pytest.raises(IntegrityError) as exc, container.store.write() as tx:
        container.selections.records.create(tx, selection["selection_id"], body, selection["job_id"])
    assert "PRIVATE_QUERY_DO_NOT_LOG" not in str(exc.value)


def test_all_matching_over_limit_fails_without_truncation(container, client, tmp_path):
    from scripts.benchmark_fixed_selection import seed

    seed(container, tmp_path, 10001, 0)
    selection, _ = prepare(client)
    run_worker(container, once=True)
    result = detail(client, selection)
    assert result["state"] == "FAILED" and result["error"]["code"] == "SELECTION_TOO_LARGE"
    assert result["snapshot_checksum"] is None


def test_exhausted_lease_is_failed_without_pretending_ready(container, client, source):
    setup(container, client, source)
    selection, _ = prepare(client)
    container.jobs.claim("crashed-worker")
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE jobs SET attempts=:n,lease_until=0 WHERE job_id=:j"),
            {"n": container.jobs.max_attempts, "j": selection["job_id"]},
        )
    run_worker(container, once=True)
    value = detail(client, selection)
    assert value["state"] == "FAILED" and value["snapshot_checksum"] is None
    assert value["error"]["code"] == "SELECTION_PREPARATION_FAILED"


@pytest.mark.parametrize("version", [True, 2])
def test_selection_schema_version_is_strict(client, container, source, version):
    setup(container, client, source)
    _, body = prepare(client)
    body["selection_schema_version"] = version
    assert (
        client.post(
            "/api/asset-selections", json=body, headers={"Idempotency-Key": "invalid-version"}
        ).status_code
        == 422
    )
    assert client.get("/api/capabilities").json()["fixed_selection_schema_versions"] == [1, 2]


def test_candidate_overflow_never_publishes_a_truncated_snapshot(container, client, source, monkeypatch):
    setup(container, client, source)
    selection, _ = prepare(client)
    original = container.assets.freeze_selection
    monkeypatch.setattr(container.assets, "freeze_selection", lambda tx, data: original(tx, data) * 10001)
    run_worker(container, once=True)
    assert detail(client, selection)["error"]["code"] == "SELECTION_TOO_LARGE"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_snapshots")).scalar() == 0


def test_schema21_backup_migrates_without_losing_user_facts(container, client, source, tmp_path):
    from pvi_core.platform.adapters.database import Database

    setup(container, client, source)
    found = browse(client)
    aid = found["items"][0]["asset_id"]
    saved = post(
        client,
        f"/api/assets/{aid}/organization",
        {"expected_revision": 0, "favorite": True, "note": "preserved old facts"},
    )
    from execution_recipe_fixtures import revert_fixture_prediction_table

    revert_fixture_prediction_table(container.store)
    with container.store.write() as tx:
        for table in (
            "manual_member_results",
        "manual_member_attempts",
        "manual_member_batches",
        "manual_album_members",
        "manual_album_events",
        "manual_albums",
        "organization_batch_items",
            "organization_attempts",
            "asset_selection_usage",
            "organization_batches",
            "asset_selection_snapshots",
            "asset_selections",
        ):
            assert tx.connection.execute(text("SELECT count(*) FROM " + table)).scalar() == 0
            tx.connection.execute(text("DROP TABLE " + table))
        tx.connection.execute(text("UPDATE alembic_version SET version_num='0021_asset_organization'"))
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "legacy21")
    maintenance().restore(tmp_path / "legacy21", tmp_path / "new22")
    db = Database(tmp_path / "new22")
    db.initialize()
    db.engine.dispose()
    restored = build(container.settings.model_copy(update={"data_dir": tmp_path / "new22"}))
    try:
        with restored.store.read() as tx:
            assert restored.store.schema_version() == SCHEMA_HEAD
            assert restored.assets.organization(tx, aid) == saved
            assert restored.store.local_user(tx) == found["store_id"]
            assert tx.connection.execute(text("SELECT count(*) FROM asset_selections")).scalar() == 0
    finally:
        restored.store.engine.dispose()
