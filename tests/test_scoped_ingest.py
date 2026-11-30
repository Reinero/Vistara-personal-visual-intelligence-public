import hashlib
import threading

import pytest
import test_scoped_preparations as s1
from PIL import Image
from sqlalchemy import text

from pvi_core.kernel.types import PVIError
from services.worker.main import run_worker


def accepted(client, container, source, value=None):
    library = s1.register(client, source)
    prep = s1.prepare(client, library, value)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    response = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "accept",
    )
    assert response.status_code == 202, response.text
    return library, prep, response.json()


def summary(client, batch):
    return client.get(f"/api/ingest/batches/{batch['batch_id']}").json()


def test_fixed_manifest_executes_without_walk_or_index(client, container, source, monkeypatch):
    raw = (source / "blue.png").read_bytes()
    _, _, batch = accepted(client, container, source)
    Image.new("RGB", (4, 4)).save(source / "late.png")
    monkeypatch.setattr(container.assets, "walk", lambda *a: pytest.fail("no traversal"))
    monkeypatch.setattr(container.assets, "finish_scan", lambda *a: pytest.fail("no missing sweep"))
    run_worker(container, once=True)
    data = summary(client, batch)
    assert data["state"] == "SUCCEEDED", data
    assert data["counts"]["succeeded"] == 1 and data["counts"]["unique_assets"] == 1
    job = client.get(f"/api/jobs/{data['job_id']}").json()
    assert job["checkpoint"]["processed"] == job["checkpoint"]["succeeded"] == job["checkpoint"]["total"] == 1
    assert job["stages"] == [{"name": "SCAN", "state": "SUCCEEDED"}]
    assert data["tagging_state"] == "NOT_PLANNED" and data["publication_state"] == "NOT_REQUESTED"
    assert len(client.get("/api/assets").json()["items"]) == 1
    assert (source / "blue.png").read_bytes() == raw
    with container.store.read() as tx:
        result = container.scopes.batch_result(tx, data["result_id"])
        assert result["items"][0]["sha256"] == hashlib.sha256(raw).hexdigest()
        assert tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar() == 0


def test_same_metadata_changed_content_is_failed_not_imported(client, container, source):
    import os

    _, _, batch = accepted(client, container, source)
    path = source / "blue.png"
    before = path.stat()
    raw = bytearray(path.read_bytes())
    raw[-1] ^= 1
    path.write_bytes(raw)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    run_worker(container, once=True)
    data = summary(client, batch)
    assert data["state"] == "FAILED"
    item = client.get(f"/api/ingest/batches/{batch['batch_id']}/items").json()["items"][0]
    assert item["error_code"] == "FILE_CHANGED_SINCE_PREVIEW"
    assert client.get("/api/assets").json()["items"] == []


def test_scoped_rescan_reuses_verified_assets_and_repairs_missing_rendition(client, container, source, monkeypatch):
    library, _, original = accepted(client, container, source)
    run_worker(container, once=True)
    assert summary(client, original)["state"] == "SUCCEEDED"
    asset = client.get("/api/assets").json()["items"][0]
    digest = hashlib.sha256((source / "blue.png").read_bytes()).hexdigest()
    files = container.assets.files
    metadata = files.renditions.metadata(digest, "fit1600")
    cached = files.renditions.root / f"{metadata['recipe_key']}-{metadata['content_hash']}.bin"
    before = cached.stat().st_mtime_ns
    monkeypatch.setattr(files, "inspect_bytes", lambda *a, **k: pytest.fail("original metadata was decoded again"))

    def rescan(key):
        prep = s1.post(client, "/api/ingest/preparations", {
            "library_id": library["library_id"], "expected_library_revision": library["revision"],
            "selection": {"include": [{"kind": "DIRECTORY", "relative_path": "", "recursive": True}]},
        }, key + "-prepare").json()
        run_worker(container, once=True)
        ready = s1.read(client, prep)
        response = s1.post(client, "/api/ingest/batches", {
            "preparation_id": prep["preparation_id"], "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        }, key)
        assert response.status_code == 202, response.text
        run_worker(container, once=True)
        assert summary(client, response.json())["state"] == "SUCCEEDED"
        assert client.get("/api/assets").json()["items"][0]["asset_id"] == asset["asset_id"]

    rescan("cached")
    assert cached.stat().st_mtime_ns == before
    cached.unlink()
    rescan("recover")
    assert files.renditions.metadata(digest, "fit1600")["state"] == "READY"


def test_cancel_queued_retry_original_manifest_and_conflict(client, container, source):
    _, _, batch = accepted(client, container, source)
    route = f"/api/ingest/batches/{batch['batch_id']}"
    cancelled = s1.post(client, route + "/cancel", {"expected_revision": batch["revision"]}, "cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "CANCELLED"
    Image.new("RGB", (4, 4)).save(source / "late.png")
    body = {"expected_revision": cancelled.json()["revision"]}
    retry = s1.post(client, route + "/retry", body, "retry")
    assert retry.status_code == 202, retry.text
    assert s1.post(client, route + "/retry", body, "retry").json() == retry.json()
    assert s1.post(client, route + "/retry", body, "another-tab").status_code == 409
    assert s1.post(client, f"/api/jobs/{retry.json()['job_id']}/retry", {}, "generic").status_code == 409
    run_worker(container, once=True)
    assert summary(client, batch)["state"] == "SUCCEEDED"
    assert len(client.get("/api/assets").json()["items"]) == 1


def test_auto_interlock_in_both_directions_even_taxonomy_disabled(client, container, source):
    library = s1.register(client, source)
    prep = s1.prepare(client, library)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE tag_prediction_settings SET auto_process_new=1"))
    body = {
        "preparation_id": prep["preparation_id"],
        "expected_revision": ready["revision"],
        "manifest_hash": ready["manifest_hash"],
    }
    response = s1.post(client, "/api/ingest/batches", body, "auto-blocked")
    assert response.json()["error"]["code"] == "AUTO_PROCESS_CONFLICT"
    with container.store.write() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM ingest_batches")).scalar() == 0
        tx.connection.execute(text("UPDATE tag_prediction_settings SET auto_process_new=0"))
    batch = s1.post(client, "/api/ingest/batches", body, "auto-off").json()
    for owner in (container.tag_projection, container.source_sets):
        with container.store.write() as tx, pytest.raises(PVIError) as exc:
            owner.settings(tx, {"auto_process_new": True})
        assert exc.value.code == "SCOPE_BATCH_BUSY"
    run_worker(container, once=True)
    assert summary(client, batch)["state"] == "SUCCEEDED"


def test_retry_partial_reuses_committed_success_and_rejects_new_content(
    client, container, source, monkeypatch
):
    (source / "broken.png").write_bytes(b"not-an-image")
    _, _, batch = accepted(client, container, source)
    run_worker(container, once=True)
    data = summary(client, batch)
    assert data["state"] == "PARTIAL"
    before_id = data["result_id"]
    original = container.scopes.inspect_item

    def checked(library, row, entry, check):
        assert entry["relative_path"] == "broken.png", "successful item must not decode again"
        return original(library, row, entry, check)

    monkeypatch.setattr(container.scopes, "inspect_item", checked)
    Image.new("RGB", (3, 3)).save(source / "broken.png")
    response = s1.post(
        client,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": data["revision"]},
        "retry",
    )
    assert response.status_code == 202, response.text
    run_worker(container, once=True)
    after = summary(client, batch)
    assert after["state"] == "PARTIAL" and after["counts"]["succeeded"] == 1
    assert after["result_id"] != before_id
    with container.store.read() as tx:
        assert container.scopes.batch_result(tx, before_id)["state"] == "PARTIAL"


def test_stop_and_stale_lease_resume_without_expanding(client, container, source):
    _, _, batch = accepted(client, container, source)
    job = container.jobs.claim("first")
    stopping = threading.Event()
    stopping.set()
    container.scoped_ingest.run(job, stopping)
    assert summary(client, batch)["state"] == "RUNNING"
    Image.new("RGB", (2, 2)).save(source / "late.png")
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE jobs SET lease_until=0 WHERE job_id=:i"), {"i": job["job_id"]})
    newer = container.jobs.claim("second")
    container.scoped_ingest.run(job, threading.Event())
    container.scoped_ingest.run(newer, threading.Event())
    assert summary(client, batch)["state"] == "SUCCEEDED"
    assert len(client.get("/api/assets").json()["items"]) == 1


def test_full_scan_then_scoped_scan_never_marks_other_file_missing(client, container, source):
    Image.new("RGB", (3, 3), "red").save(source / "keep.png")
    lib = s1.register(client, source)
    s1.post(client, "/api/libraries/scan", {"library_id": lib["library_id"]}, "full")
    run_worker(container, once=True)
    prep = s1.prepare(client, lib, {"include": [{"relative_path": "blue.png", "kind": "FILE"}]})
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    before = client.get("/api/assets").json()["items"]
    batch = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "scope",
    ).json()
    run_worker(container, once=True)
    assert summary(client, batch)["state"] == "SUCCEEDED"
    assert {a["asset_id"] for a in client.get("/api/assets").json()["items"]} == {
        a["asset_id"] for a in before
    }
    with container.store.read() as tx:
        files = tx.connection.execute(text("SELECT status FROM asset_files")).scalars().all()
        assert files == ["AVAILABLE", "AVAILABLE"]


def test_duplicate_paths_count_as_one_asset_and_hidden_view_masks(client, container, source):
    (source / "copy.png").write_bytes((source / "blue.png").read_bytes())
    _, _, batch = accepted(client, container, source)
    run_worker(container, once=True)
    data = summary(client, batch)
    assert data["counts"]["succeeded"] == 2 and data["counts"]["unique_assets"] == 1
    path = f"/api/ingest/batches/{batch['batch_id']}/items?view=assets"
    assert len(client.get(path).json()["items"]) == 1
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1"))
    assert client.get(path).json()["items"] == []


def test_cancel_after_success_retains_item_and_retry_only_remaining(client, container, source, monkeypatch):
    Image.new("RGB", (4, 4), "red").save(source / "second.png")
    _, _, batch = accepted(client, container, source)
    original = container.scopes.inspect_item

    def cancel_second(lib, prep, entry, check):
        if entry["relative_path"] == "second.png":
            data = summary(client, batch)
            assert (
                s1.post(
                    client,
                    f"/api/ingest/batches/{batch['batch_id']}/cancel",
                    {"expected_revision": data["revision"]},
                    "cancel",
                ).status_code
                == 200
            )
        return original(lib, prep, entry, check)

    monkeypatch.setattr(container.scopes, "inspect_item", cancel_second)
    run_worker(container, once=True)
    data = summary(client, batch)
    assert data["state"] == "PARTIAL" and data["counts"]["succeeded"] == 1
    monkeypatch.setattr(container.scopes, "inspect_item", original)
    s1.post(
        client,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": data["revision"]},
        "retry",
    )
    run_worker(container, once=True)
    assert summary(client, batch)["counts"]["succeeded"] == 2


def test_result_commit_fault_reconciles_and_snapshot_is_immutable(client, container, source, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    _, _, batch = accepted(client, container, source)
    original = container.scopes.finish_batch
    calls = 0

    def fail_once(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(28, "synthetic result storage full")
        return original(*args)

    monkeypatch.setattr(container.scopes, "finish_batch", fail_once)
    run_worker(container, once=True)
    data = summary(client, batch)
    assert data["state"] == "PARTIAL" and data["counts"]["succeeded"] == 1
    with pytest.raises(IntegrityError):
        with container.store.write() as tx:
            tx.connection.execute(text("UPDATE ingest_results SET data_json='{}'"))
    assert (
        client.get(f"/api/ingest/batches/{batch['batch_id']}/results/{data['result_id']}").status_code == 200
    )
    s1.post(
        client,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": data["revision"]},
        "retry",
    )
    run_worker(container, once=True)
    assert summary(client, batch)["state"] == "SUCCEEDED"


def test_backup_restore_pending_job_and_completed_result(client, container, source, tmp_path):
    from pvi_core.bootstrap.container import build, maintenance
    from pvi_core.platform.config import Settings

    _, _, batch = accepted(client, container, source)
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "queued-backup")
    maintenance().restore(tmp_path / "queued-backup", tmp_path / "restored")
    restored = build(Settings(data_dir=tmp_path / "restored"))
    try:
        run_worker(restored, once=True)
        with restored.store.read() as tx:
            data = restored.scoped_ingest.summary(tx, batch["batch_id"])
            assert data["state"] == "SUCCEEDED"
        maintenance().backup(restored.store, restored.settings.data_dir, tmp_path / "complete-backup")
        maintenance().restore(tmp_path / "complete-backup", tmp_path / "complete-restored")
    finally:
        restored.store.engine.dispose()


@pytest.mark.parametrize("damage", ["attempt", "result", "history"])
def test_restore_rejects_execution_reference_damage(client, container, source, tmp_path, damage):
    import json
    import sqlite3

    from pvi_core.bootstrap.container import maintenance

    accepted(client, container, source)
    run_worker(container, once=True)
    backup = tmp_path / "backup"
    maintenance().backup(container.store, container.settings.data_dir, backup)
    dbpath = backup / "pvi.sqlite3"
    with sqlite3.connect(dbpath) as db:
        if damage == "attempt":
            db.execute("UPDATE ingest_batches SET current_attempt_id='missing'")
        elif damage == "result":
            db.execute("UPDATE ingest_batches SET result_id='missing'")
        else:
            db.execute("DELETE FROM ingest_items")
    manifest = backup / "manifest.json"
    data = json.loads(manifest.read_text())
    data["files"]["pvi.sqlite3"] = hashlib.sha256(dbpath.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(data))
    with pytest.raises(PVIError) as exc:
        maintenance().restore(backup, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"


def test_known_accept_receipt_replays_without_loading_missing_manifest(client, container, source):
    _, prep, batch = accepted(client, container, source)
    with container.store.read() as tx:
        row = container.scopes.preparation(tx, prep["preparation_id"])
    (container.settings.data_dir / row["manifest_ref"]).unlink()
    response = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": row["revision"] - 1,
            "manifest_hash": row["manifest_hash"],
        },
        "accept",
    )
    assert response.status_code == 202 and response.json() == batch


def test_accept_validates_large_manifest_outside_write_lock_and_rolls_back(
    client, container, source, monkeypatch
):
    import sqlite3

    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    original = container.scopes.manifest

    def checked(row):
        with sqlite3.connect(container.store.path, timeout=0) as db:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
        return original(row)

    monkeypatch.setattr(container.scopes, "manifest", checked)
    submit = container.jobs.submit_scope_execution

    def fault(*args):
        raise PVIError("INJECTED", "synthetic registration failure", 409)

    monkeypatch.setattr(container.jobs, "submit_scope_execution", fault)
    body = {
        "preparation_id": prep["preparation_id"],
        "expected_revision": ready["revision"],
        "manifest_hash": ready["manifest_hash"],
    }
    assert s1.post(client, "/api/ingest/batches", body, "once").status_code == 409
    assert s1.read(client, prep)["state"] == "READY"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM ingest_batches")).scalar() == 0
    monkeypatch.setattr(container.jobs, "submit_scope_execution", submit)
    assert s1.post(client, "/api/ingest/batches", body, "once").status_code == 202


def test_thumbnail_junction_cannot_write_outside_cache(client, container, source, tmp_path):
    import os
    import subprocess

    if os.name != "nt":
        pytest.skip("Windows junction fixture")
    _, _, batch = accepted(client, container, source)
    target = tmp_path / "outside-cache"
    target.mkdir()
    junction = container.settings.data_dir / "thumbnails"
    assert not list(junction.iterdir())
    junction.rmdir()
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(target)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    try:
        run_worker(container, once=True)
        assert summary(client, batch)["state"] == "FAILED"
        assert list(target.iterdir()) == []
    finally:
        os.rmdir(junction)


def test_external_auto_change_fails_closed_and_blocks_scheduling(client, container, source, monkeypatch):
    _, _, batch = accepted(client, container, source)
    original = container.scopes.inspect_item

    def change_auto(*args):
        with container.store.write() as tx:
            tx.connection.execute(text("UPDATE tag_prediction_settings SET auto_process_new=1"))
        return original(*args)

    monkeypatch.setattr(container.scopes, "inspect_item", change_auto)
    run_worker(container, once=True)
    data = summary(client, batch)
    assert data["error_code"] == "AUTO_PROCESS_CONFLICT"
    with container.store.read() as tx, pytest.raises(PVIError):
        container.scoped_ingest.guard_auto_enable(tx)
    assert client.get("/api/assets").json()["items"] == []
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE tag_prediction_settings SET auto_process_new=0"))
    monkeypatch.setattr(container.scopes, "inspect_item", original)
    s1.post(
        client,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": data["revision"]},
        "retry",
    )
    run_worker(container, once=True)
    assert summary(client, batch)["state"] == "SUCCEEDED"


def test_schema18_accepted_stub_migrates_without_starting_execution(client, container, source, tmp_path):
    from pvi_core.bootstrap.container import maintenance
    from pvi_core.platform.adapters.database import Database

    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    container.scopes.enqueue_batch = s1.legacy_accept_stub
    batch = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "legacy",
    ).json()
    from execution_recipe_fixtures import revert_fixture_prediction_table

    revert_fixture_prediction_table(container.store)
    with container.store.write() as tx:
        for name in (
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
            "asset_organization_events",
            "ingest_handoff_publications",
            "ingest_handoff_groups",
            "ingest_handoffs",
            "ingest_tag_intents",
            "ingest_results",
            "ingest_item_history",
            "ingest_items",
            "ingest_attempts",
        ):
            assert tx.connection.execute(text("SELECT count(*) FROM " + name)).scalar() == 0
            tx.connection.execute(text("DROP TABLE " + name))
        for column in ("current_attempt_id", "result_id", "error_code"):
            tx.connection.execute(text("ALTER TABLE ingest_batches DROP COLUMN " + column))
        tx.connection.execute(text("UPDATE ingest_batches SET state='QUEUED'"))
        tx.connection.execute(text("DELETE FROM revisions WHERE name='asset_user'"))
        tx.connection.execute(text("UPDATE alembic_version SET version_num='0018_scoped_preparations'"))
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "legacy")
    maintenance().restore(tmp_path / "legacy", tmp_path / "restored")
    store = Database(tmp_path / "restored")
    try:
        store.initialize()
        with store.read() as tx:
            row = (
                tx.connection.execute(
                    text("SELECT * FROM ingest_batches WHERE batch_id=:b"), {"b": batch["batch_id"]}
                )
                .mappings()
                .one()
            )
            assert row["state"] == "FAILED" and row["error_code"] == "EXECUTION_RECORD_MISSING"
            assert tx.connection.execute(text("SELECT count(*) FROM ingest_attempts")).scalar() == 0
            assert tx.connection.execute(text("SELECT count(*) FROM assets")).scalar() == 0
    finally:
        store.engine.dispose()


def test_import_options_remain_available_without_tagging(client, container):
    caps = client.get("/api/capabilities").json()
    assert caps["features"]["assets.scoped_ingest"]["available"]
    assert caps["scoped_ingest_contract_version"] == 1
    response = client.get("/api/ingest/options")
    assert response.status_code == 200
    data = response.json()
    assert data["source_context"] is None
    assert data["source_names"] == {}
    assert data["tagging_reason"]
    assert data["max_bytes"] == container.settings.images.max_bytes
    assert not data["auto_process_new"]


def test_batch_summary_selection_and_error_filter_cursor(client, container, source):
    (source / "broken1.png").write_bytes(b"bad image one")
    (source / "broken2.png").write_bytes(b"bad image two")
    _, prep, batch = accepted(client, container, source)
    run_worker(container, once=True)
    data = summary(client, batch)
    assert data["selection"] == s1.read(client, prep)["selection"]
    route = f"/api/ingest/batches/{batch['batch_id']}/items"
    first = client.get(route, params={"state": "FAILED", "limit": 1}).json()
    assert first["next_cursor"]
    code = first["items"][0]["error_code"]
    filtered = client.get(route, params={"error_code": code}).json()
    assert filtered["items"] and all(i["error_code"] == code for i in filtered["items"])
    # Even identical rows cannot authorize a cursor from a different filter.
    assert (
        client.get(
            route, params={"state": "FAILED", "error_code": code, "cursor": first["next_cursor"]}
        ).status_code
        == 409
    )


def test_batch_asset_cursor_cannot_cross_identical_batches(client, container, source):
    Image.new("RGB", (20, 20), "green").save(source / "green.png")
    library, _, first = accepted(client, container, source)
    run_worker(container, once=True)
    prep = s1.prepare(client, library, key="next-preparation")
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    response = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "second-batch",
    )
    assert response.status_code == 202, response.text
    run_worker(container, once=True)
    second = response.json()
    first_page = client.get(
        f"/api/ingest/batches/{first['batch_id']}/items", params={"view": "assets", "limit": 1}
    ).json()
    assert first_page["next_cursor"]
    assert (
        client.get(
            f"/api/ingest/batches/{second['batch_id']}/items",
            params={"view": "assets", "limit": 1, "cursor": first_page["next_cursor"]},
        ).status_code
        == 409
    )
