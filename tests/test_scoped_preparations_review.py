"""Independent S1 counterexamples, using generated files and disposable databases only."""

import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import threading

import pytest
import test_scoped_preparations as s1
from sqlalchemy import text

from pvi_core.bootstrap.container import maintenance
from pvi_core.kernel.ingest_manifest import validate_manifest
from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import ImagesConfig
from services.worker.main import run_worker


@pytest.mark.parametrize("limit", ["max_bytes", "max_total_bytes", "max_files", "max_manifest_bytes"])
def test_queued_preparation_obeys_tightened_policy(client, container, source, limit, monkeypatch):
    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    if limit == "max_bytes":
        container.scopes.images = ImagesConfig(max_bytes=1)
    else:
        container.scopes.budgets[limit] = 1
    monkeypatch.setattr(container.scopes.files, "prepare", lambda *args: pytest.fail("must fail before IO"))
    run_worker(container, once=True)
    result = s1.read(client, prep)
    assert result["state"] == "FAILED" and result["error"]["code"] == "RESOURCE_POLICY_CHANGED"


def test_ready_read_remains_valid_but_accept_rechecks_all_budgets(client, container, source):
    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    container.scopes.budgets["max_files"] = 1
    assert s1.items(client, prep).status_code == 200
    response = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
    )
    assert response.json()["error"]["code"] == "RESOURCE_POLICY_CHANGED"


def test_disabled_execution_does_not_load_manifest_under_write_transaction(
    client, container, source, monkeypatch
):
    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    container.scopes.enqueue_batch = None
    monkeypatch.setattr(container.scopes, "manifest", lambda row: pytest.fail("execution is closed"))
    response = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
    )
    assert response.json()["error"]["code"] == "SCOPE_EXECUTION_NOT_READY"


@pytest.mark.parametrize("damage", ["identity", "mtime", "counts", "size_bool", "huge_limit"])
def test_rehashed_structurally_invalid_manifest_rejected(client, container, source, damage):
    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    run_worker(container, once=True)
    with container.store.read() as tx:
        row = container.scopes.records.get(tx, prep["preparation_id"])
    data = copy.deepcopy(container.scopes.manifest(row))
    if damage == "identity":
        data["items"][0]["file_identity"] = {"inode": "not-a-file"}
    elif damage == "mtime":
        data["items"][0].pop("mtime_ns")
    elif damage == "counts":
        data["counts"]["read_bytes"] += 1
    elif damage == "size_bool":
        data["items"][0]["size"] = True
    else:
        row["limits"]["max_manifest_bytes"] = data["limits"]["max_manifest_bytes"] = 2**70
    row["manifest_hash"] = checksum(data)
    with pytest.raises(PVIError) as exc:
        validate_manifest(data, row)
    assert exc.value.code == "MANIFEST_CORRUPT"


@pytest.mark.parametrize(
    "damage", ["table", "trigger", "ready_without_manifest", "job_identity", "job_payload", "timestamp"]
)
def test_restore_rejects_database_damage_even_with_updated_outer_hash(
    client, container, source, tmp_path, damage
):
    lib = s1.register(client, source)
    if damage != "table":
        prep = s1.prepare(client, lib)
        if damage not in {"ready_without_manifest", "job_identity", "job_payload"}:
            run_worker(container, once=True)
    destination = tmp_path / "backup"
    maintenance().backup(container.store, container.settings.data_dir, destination)
    path = destination / "pvi.sqlite3"
    with sqlite3.connect(path) as db:
        if damage == "table":
            db.execute("DROP TABLE ingest_batches")
            db.execute("DROP TABLE ingest_preparations")
        elif damage == "trigger":
            db.execute("DROP TRIGGER ingest_manifest_immutable")
        elif damage == "ready_without_manifest":
            db.execute("UPDATE jobs SET state='SUCCEEDED' WHERE job_id=?", (prep["job_id"],))
        elif damage == "job_identity":
            db.execute("UPDATE jobs SET payload_json='{}' WHERE job_id=?", (prep["job_id"],))
        elif damage == "job_payload":
            db.execute("UPDATE jobs SET payload_json='[]' WHERE job_id=?", (prep["job_id"],))
        else:
            db.execute("UPDATE ingest_preparations SET expires_at=NULL")
    manifest = destination / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["files"]["pvi.sqlite3"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(PVIError) as exc:
        maintenance().restore(destination, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"
    assert not (tmp_path / "rejected/db/pvi.sqlite3").exists()


def test_manifest_folder_junction_cannot_redirect_output(client, container, source, tmp_path):
    if os.name != "nt":
        pytest.skip("Windows junction policy")
    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    outside = tmp_path / "unmanaged"
    outside.mkdir()
    junction = container.settings.data_dir / "ingest-manifests"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    try:
        run_worker(container, once=True)
        assert s1.read(client, prep)["error"]["code"] == "ROOT_POLICY_VIOLATION"
        assert list(outside.iterdir()) == []
    finally:
        # Remove only this synthetic junction, never its target or any source tree.
        os.rmdir(junction)


def test_exclusive_manifest_temp_cannot_overwrite_hardlink(container, tmp_path):
    original = tmp_path / "sentinel"
    original.write_bytes(b"unchanged")
    folder = container.settings.data_dir / "ingest-manifests"
    folder.mkdir()
    os.link(original, folder / "collision.tmp")
    with pytest.raises(FileExistsError):
        container.scopes.files.write_manifest(
            container.settings.data_dir, "ingest-manifests/final.json", "collision", b"bad"
        )
    assert original.read_bytes() == b"unchanged"


def test_cancel_terminal_is_noop_and_stale_lease_cannot_publish(client, container, source):
    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    job = container.jobs.claim("old-worker")
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE jobs SET lease_until=0 WHERE job_id=:j"), {"j": job["job_id"]})
    new_job = container.jobs.claim("new-worker")
    with pytest.raises(PVIError) as exc:
        container.scopes.run(job, threading.Event())
    assert exc.value.code == "LEASE_LOST"
    container.scopes.run(new_job, threading.Event())
    ready = s1.read(client, prep)
    route = f"/api/ingest/preparations/{prep['preparation_id']}/cancel"
    cancelled = s1.post(client, route, {"expected_revision": ready["revision"]}, "cancel").json()
    completed_task = client.get(f"/api/jobs/{prep['job_id']}").json()
    assert completed_task["state"] == "SUCCEEDED"
    assert not completed_task["available_actions"]["cancel"]["allowed"]
    again = s1.post(client, route, {"expected_revision": cancelled["revision"]}, "another-tab").json()
    assert again == cancelled
    assert s1.items(client, prep).status_code == 409


def test_accepted_expired_manifest_and_receipt_survive_backup(client, container, source, tmp_path):
    import time

    from pvi_core.bootstrap.container import build
    from pvi_core.platform.config import Settings

    lib = s1.register(client, source)
    prep = s1.prepare(client, lib)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    container.scopes.enqueue_batch = s1.legacy_accept_stub
    body = {
        "preparation_id": prep["preparation_id"],
        "expected_revision": ready["revision"],
        "manifest_hash": ready["manifest_hash"],
    }
    accepted = s1.post(client, "/api/ingest/batches", body, "accepted").json()
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE ingest_preparations SET ready_at=:r,expires_at=:e"),
            {"r": time.time() - 7200, "e": time.time() - 3600},
        )
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(Settings(data_dir=tmp_path / "restored"))
    try:
        with restored.store.read() as tx:
            assert restored.scopes.get(tx, prep["preparation_id"])["state"] == "ACCEPTED"
            assert restored.scopes.items(tx, prep["preparation_id"], None, 50)["items"]
        # The restored application must replay the historical receipt without starting a new executor.
        result = restored.store.mutate(
            "POST",
            "/api/ingest/batches",
            "accepted",
            body,
            lambda tx: pytest.fail("must replay before any new validation"),
        )
        assert result == (202, accepted)
    finally:
        restored.store.engine.dispose()
