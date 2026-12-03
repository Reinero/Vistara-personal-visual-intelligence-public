import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image
from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings
from services.worker.main import run_worker


def legacy_accept_stub(tx, batch, row):
    # Model an S1-only receipt without an executor, as a migrated 0018 record.
    tx.connection.execute(
        text(
            "UPDATE ingest_batches SET state='FAILED',error_code='EXECUTION_RECORD_MISSING' WHERE batch_id=:b"
        ),
        {"b": batch},
    )
    return {"job_id": row["job_id"]}


def post(client, path, body, key="op"):
    return client.post(path, json=body, headers={"Idempotency-Key": key})


def register(client, source):
    result = post(client, "/api/libraries", {"root": str(source), "display_name": "Synthetic"}, "library")
    assert result.status_code == 201, result.text
    return result.json()


def selection(path="", recursive=True, **extra):
    return {"include": [{"relative_path": path, "kind": "DIRECTORY", "recursive": recursive}], **extra}


def prepare(client, library, value=None, key="prepare"):
    result = post(
        client,
        "/api/ingest/preparations",
        {
            "library_id": library["library_id"],
            "expected_library_revision": library["revision"],
            "selection": value or selection(),
        },
        key,
    )
    assert result.status_code == 202, result.text
    return result.json()


def read(client, prep):
    return client.get(f"/api/ingest/preparations/{prep['preparation_id']}").json()


def items(client, prep, **params):
    return client.get(f"/api/ingest/preparations/{prep['preparation_id']}/items", params=params)


def test_preparation_is_read_only_fixed_and_durable(client, container, source):
    library = register(client, source)
    original = (source / "blue.png").read_bytes()
    prep = prepare(client, library)
    assert prep["state"] == "QUEUED"
    run_worker(container, once=True)
    ready = read(client, prep)
    assert ready["state"] == "READY", ready
    frozen = items(client, prep).json()["items"]
    assert frozen[0]["sha256"] == hashlib.sha256(original).hexdigest()
    assert frozen[0]["state"] == "HASHED_PENDING_DECODE"
    Image.new("RGB", (3, 3)).save(source / "later.png")
    assert items(client, prep).json()["items"] == frozen
    assert client.get("/api/assets").json()["items"] == []
    assert (source / "blue.png").read_bytes() == original
    other = build(container.settings)
    try:
        with other.store.read() as tx:
            assert other.scopes.items(tx, prep["preparation_id"], None, 50)["items"] == frozen
    finally:
        other.store.engine.dispose()
    # Disabling the execution seam preserves the historical S1-only behavior.
    container.scopes.enqueue_batch = None
    response = post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "accept",
    )
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "SCOPE_EXECUTION_NOT_READY"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM ingest_batches")).scalar() == 0


@pytest.mark.parametrize(
    "path",
    [
        "../secret",
        "/absolute",
        "C:/secret",
        "a//b",
        "a/../b",
        "a:stream",
        "NUL",
        "a/CON.txt",
        "a.",
        "a/ ",
        "\\\\server\\share",
    ],
)
def test_path_policy_is_validated_before_discovery(client, source, path):
    library = register(client, source)
    response = post(
        client,
        "/api/ingest/preparations",
        {"library_id": library["library_id"], "expected_library_revision": 1, "selection": selection(path)},
        "bad",
    )
    assert response.status_code == 422
    assert (
        client.post(
            f"/api/libraries/{library['library_id']}/browse", json={"relative_path": path}
        ).status_code
        == 422
    )


def test_overlap_exclude_recursive_filters_and_pagination(client, container, source):
    (source / "a").mkdir()
    (source / "ab").mkdir()
    for path in (source / "a" / "one.png", source / "ab" / "two.png"):
        Image.new("RGB", (4, 4)).save(path)
    (source / "movie.mp4").write_bytes(b"synthetic")
    library = register(client, source)
    value = selection(exclude=[{"relative_path": "a", "kind": "DIRECTORY"}])
    value["include"].append({"relative_path": "ab/two.png", "kind": "FILE", "recursive": False})
    prep = prepare(client, library, value)
    run_worker(container, once=True)
    page = items(client, prep, limit=1).json()
    assert page["items"][0]["relative_path"] == "ab/two.png"
    assert (
        items(client, prep, cursor=page["next_cursor"], limit=1).json()["items"][0]["relative_path"]
        == "blue.png"
    )
    assert read(client, prep)["counts"]["skipped_by_reason"]["UNSUPPORTED_FORMAT"] == 1
    second = prepare(client, library, selection(recursive=False), "second")
    run_worker(container, once=True)
    assert [r["relative_path"] for r in items(client, second).json()["items"]] == ["blue.png"]
    assert items(client, second, cursor=page["next_cursor"]).status_code == 409


def test_prepare_idempotency_and_library_exclusion(client, container, source):
    library = register(client, source)
    prep = prepare(client, library)
    assert prepare(client, library) == prep
    response = post(client, "/api/libraries/scan", {"library_id": library["library_id"]}, "scan")
    assert response.status_code == 409
    assert (
        post(
            client, f"/api/libraries/{library['library_id']}/disable", {"expected_revision": 1}, "disable"
        ).status_code
        == 409
    )
    response = post(
        client,
        "/api/ingest/preparations",
        {"library_id": library["library_id"], "expected_library_revision": 1, "selection": selection()},
        "other-tab",
    )
    assert response.status_code == 409
    cancelled = post(
        client,
        f"/api/ingest/preparations/{prep['preparation_id']}/cancel",
        {"expected_revision": 1},
        "cancel",
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "CANCELLED"
    # Generic retry must never fall through to whole-library scan.
    assert post(client, f"/api/jobs/{prep['job_id']}/retry", {}, "retry").status_code == 409
    assert (
        post(
            client,
            f"/api/ingest/preparations/{prep['preparation_id']}/cancel",
            {"expected_revision": 1},
            "cancel",
        ).json()
        == cancelled.json()
    )
    assert (
        post(
            client,
            f"/api/ingest/preparations/{prep['preparation_id']}/cancel",
            {"expected_revision": 1},
            "other-cancel",
        ).status_code
        == 409
    )


@pytest.mark.parametrize(
    "budget,value",
    [
        ("max_files", 0),
        ("max_directories", 0),
        ("max_total_bytes", 1),
        ("max_seconds", 0),
        ("max_manifest_bytes", 1),
    ],
)
def test_limits_fail_without_ready_or_assets(client, container, source, budget, value):
    library = register(client, source)
    container.scopes.budgets[budget] = value
    prep = prepare(client, library)
    run_worker(container, once=True)
    result = read(client, prep)
    assert result["state"] == "FAILED"
    assert result["error"]["code"] == "SCOPE_LIMIT_EXCEEDED"
    assert items(client, prep).status_code == 409
    assert client.get("/api/assets").json()["items"] == []


def test_repeat_preparation_validates_manifest_without_opening_original(client, container, source, monkeypatch):
    library = register(client, source)
    first = prepare(client, library)
    run_worker(container, once=True)
    original = items(client, first).json()["items"][0]
    second = prepare(client, library, key="repeat")
    monkeypatch.setattr(container.scopes.files, "hash_file",
                        lambda *args: pytest.fail("unchanged original reopened"))
    run_worker(container, once=True)
    repeat = items(client, second).json()["items"][0]
    assert repeat["hash_reused"] and repeat["sha256"] == original["sha256"]
    counts = read(client, second)["counts"]
    assert (counts["hashed"], counts["reused"], counts["originals_read"], counts["read_bytes"]) == (1, 1, 0, 0)


def test_metadata_equality_does_not_reuse_content_hash(client, container, source):
    library = register(client, source)
    first = prepare(client, library)
    run_worker(container, once=True)
    first_item = items(client, first).json()["items"][0]
    path = source / "blue.png"
    stamp = path.stat()
    raw = bytearray(path.read_bytes())
    raw[-1] ^= 1
    path.write_bytes(raw)  # Still hashed; decoding is explicitly deferred to S2.
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    second = prepare(client, library, key="second")
    run_worker(container, once=True)
    assert items(client, second).json()["items"][0]["sha256"] != first_item["sha256"]
    assert items(client, first).json()["items"][0] == first_item


def test_manifest_corruption_and_backup_reference_closure(client, container, source, tmp_path):
    library = register(client, source)
    prep = prepare(client, library)
    run_worker(container, once=True)
    ops = maintenance()
    ops.backup(container.store, container.settings.data_dir, tmp_path / "backup")
    ops.restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(Settings(data_dir=tmp_path / "restored"))
    with restored.store.read() as tx:
        assert restored.scopes.items(tx, prep["preparation_id"], None, 50)["items"]
    restored.store.engine.dispose()
    with container.store.read() as tx:
        row = container.scopes.records.get(tx, prep["preparation_id"])
    path = container.settings.data_dir / row["manifest_ref"]
    path.write_text("{}", encoding="utf-8")
    assert items(client, prep).status_code == 409
    with pytest.raises(PVIError, match="Scope manifest"):
        ops.backup(container.store, container.settings.data_dir, tmp_path / "bad-backup")


def test_running_cancellation_and_crash_recovery(client, container, source):
    library = register(client, source)
    prep = prepare(client, library)
    claimed = container.jobs.claim("crashed")
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE jobs SET lease_until=0 WHERE job_id=:j"), {"j": claimed["job_id"]})
    run_worker(container, once=True)
    assert read(client, prep)["state"] == "READY"
    fresh = prepare(client, library, key="cancel-running")
    job = container.jobs.claim("manual")
    with container.store.write() as tx:
        container.jobs.cancel(tx, job["job_id"])
    container.scopes.run(job, threading.Event())
    assert read(client, fresh)["state"] == "CANCELLED"
    assert items(client, fresh).status_code == 409


def test_browse_pages_bound_to_directory_snapshot(client, source):
    library = register(client, source)
    (source / "second.txt").write_text("synthetic")
    route = f"/api/libraries/{library['library_id']}/browse"
    first = client.post(route, json={"limit": 1}).json()
    assert first["next_cursor"]
    (source / "third.txt").write_text("synthetic")
    assert client.post(route, json={"limit": 1, "cursor": first["next_cursor"]}).status_code == 409
    assert client.post(route, json={}, headers={"Authorization": ""}).status_code == 401


def test_accept_registration_is_atomic_once_and_expiry_does_not_destroy_accepted(client, container, source):
    library = register(client, source)
    prep = prepare(client, library)
    run_worker(container, once=True)
    ready = read(client, prep)
    # Synthetic future-executor stub tests the S1 transaction seam, never scans files.
    container.scopes.enqueue_batch = legacy_accept_stub
    body = {
        "preparation_id": prep["preparation_id"],
        "expected_revision": ready["revision"],
        "manifest_hash": ready["manifest_hash"],
    }

    def accept(key):
        return container.store.mutate(
            "POST",
            "/api/ingest/batches",
            key,
            body,
            lambda tx: (
                202,
                container.scopes.accept(
                    tx, body["preparation_id"], body["expected_revision"], body["manifest_hash"]
                ),
            ),
        )

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(accept, ["once", "once"]))
    assert results[0] == results[1]
    with pytest.raises(PVIError) as exc:
        accept("second-tab")
    assert exc.value.code == "PREPARATION_ALREADY_ACCEPTED"
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE ingest_preparations SET expires_at=0"))
    assert accept("once") == results[0]
    assert read(client, prep)["state"] == "ACCEPTED"
    assert items(client, prep).status_code == 200


def test_root_replacement_and_unreadable_range_are_failures(client, container, source, monkeypatch):
    library = register(client, source)
    prep = prepare(client, library)

    def fail(*args):
        raise PermissionError("synthetic denial")

    monkeypatch.setattr(container.scopes.files, "entries", fail)
    run_worker(container, once=True)
    assert read(client, prep)["state"] == "FAILED"
    assert read(client, prep)["error"]["code"] == "PATH_UNREADABLE"


def test_expired_preparation_requires_new_confirmation(client, container, source):
    library = register(client, source)
    prep = prepare(client, library)
    run_worker(container, once=True)
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE ingest_preparations SET expires_at=:t"), {"t": time.time() - 1})
    assert read(client, prep)["state"] == "EXPIRED"
    assert items(client, prep).status_code == 409


def test_open_handle_escape_is_rejected_before_hash(client, container, source, monkeypatch, tmp_path):
    from pvi_core.assets.adapters import scope_files

    library = register(client, source)
    prep = prepare(client, library)
    monkeypatch.setattr(scope_files, "final_path", lambda stream: tmp_path / "outside.png")
    run_worker(container, once=True)
    assert read(client, prep)["error"]["code"] == "ROOT_POLICY_VIOLATION"
    assert items(client, prep).status_code == 409


def test_parent_replacement_cannot_change_manifest_root(client, container, source):
    library = register(client, source)
    prep = prepare(client, library)
    moved = source.with_name("old-source")
    source.rename(moved)
    source.mkdir()
    (source / "blue.png").write_bytes((moved / "blue.png").read_bytes())
    run_worker(container, once=True)
    assert read(client, prep)["error"]["code"] == "ROOT_POLICY_VIOLATION"


def test_directory_is_pinned_during_hash_on_windows(container, source):
    if os.name != "nt":
        pytest.skip("Windows directory handle sharing contract")
    parent = source / "child"
    parent.mkdir()
    path = parent / "one.png"
    Image.new("RGB", (3, 3)).save(path)
    root_id = container.scopes.files.root({"root": str(source)})[1]

    def check(size):
        with pytest.raises(OSError):
            parent.rename(source / "moved")

    result = container.scopes.files.hash_file(path, source, root_id, 4096, check)
    assert result["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_changed_during_hash_not_published(client, container, source, monkeypatch):
    library = register(client, source)
    prep = prepare(client, library)
    original = container.scopes.files.hash_file

    def racing(path, root, root_id, maximum, check):
        changed = False

        def modify(size):
            nonlocal changed
            check(size)
            if size and not changed:
                changed = True
                # Competing writer in a synthetic source, not application writeback.
                path.write_bytes(path.read_bytes() + b"changed")

        return original(path, root, root_id, maximum, modify)

    monkeypatch.setattr(container.scopes.files, "hash_file", racing)
    run_worker(container, once=True)
    assert read(client, prep)["error"]["code"] == "CHANGED_DURING_READ"
    assert items(client, prep).status_code == 409


def test_accept_transaction_rolls_back_if_executor_registration_fails(client, container, source):
    library = register(client, source)
    prep = prepare(client, library)
    run_worker(container, once=True)
    ready = read(client, prep)

    def fail(*args):
        raise PVIError("SYNTHETIC_FAILURE", "injected", 409)

    container.scopes.enqueue_batch = fail
    response = post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "rollback",
    )
    assert response.status_code == 409
    assert read(client, prep)["state"] == "READY"
    with container.store.read() as tx:
        assert not tx.connection.execute(text("SELECT 1 FROM ingest_batches")).first()
        assert not tx.connection.execute(
            text("SELECT 1 FROM operation_receipts WHERE key='rollback'")
        ).first()


def test_backup_missing_manifest_rejected_even_with_rehashed_inventory(client, container, source, tmp_path):
    library = register(client, source)
    prepare(client, library)
    run_worker(container, once=True)
    backup = tmp_path / "backup-missing"
    maintenance().backup(container.store, container.settings.data_dir, backup)
    path = backup / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["files"] = {k: v for k, v in data["files"].items() if not k.startswith("ingest-manifests/")}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(PVIError) as exc:
        maintenance().restore(backup, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"
    assert not (tmp_path / "rejected/db/pvi.sqlite3").exists()


def test_manifest_registration_failure_recovers_without_publishing_partial(
    client, container, source, monkeypatch
):
    library = register(client, source)
    prep = prepare(client, library)
    original = container.scopes.records.ready

    def fail(*args):
        raise OSError(28, "synthetic disk full")

    monkeypatch.setattr(container.scopes.records, "ready", fail)
    run_worker(container, once=True)
    assert read(client, prep)["error"]["code"] == "DISK_FULL"
    assert items(client, prep).status_code == 409
    monkeypatch.setattr(container.scopes.records, "ready", original)
    fresh = prepare(client, library, key="new-explicit-prepare")
    run_worker(container, once=True)
    assert read(client, fresh)["state"] == "READY"


def test_nonrecursive_directory_limit_and_filtered_files_count(client, container, source):
    library = register(client, source)
    (source / "a").mkdir()
    (source / "b").mkdir()
    container.scopes.budgets["max_directories"] = 2
    prep = prepare(client, library, selection(recursive=False))
    run_worker(container, once=True)
    assert read(client, prep)["error"]["code"] == "SCOPE_LIMIT_EXCEEDED"

    container.scopes.budgets["max_directories"] = 10000
    container.scopes.budgets["max_files"] = 0
    prep = prepare(
        client, library, selection(exclude=[{"relative_path": "blue.png", "kind": "FILE"}]), "excluded"
    )
    run_worker(container, once=True)
    assert read(client, prep)["error"]["code"] == "SCOPE_LIMIT_EXCEEDED"


def test_long_paths_and_utc_modified_bounds(client, container, source):
    parent = source
    for i in range(5):
        parent = parent / (str(i) + "x" * 40)
    parent.mkdir(parents=True)
    path = parent / "long.png"
    Image.new("RGB", (4, 4)).save(path)
    assert len(str(path)) > 260
    os.utime(path, (1000, 1000))
    library = register(client, source)
    value = selection(
        filters={"modified_from": "1970-01-01T00:16:40Z", "modified_before": "1970-01-01T00:16:41Z"}
    )
    prep = prepare(client, library, value)
    run_worker(container, once=True)
    result = items(client, prep).json()["items"]
    assert len(result) == 1 and result[0]["relative_path"].endswith("long.png")


def test_frozen_input_database_updates_are_rejected(client, container, source):
    from sqlalchemy.exc import IntegrityError

    library = register(client, source)
    prep = prepare(client, library)
    run_worker(container, once=True)
    for assignment in ("selection_json='{}'", "manifest_hash='tampered'"):
        with pytest.raises(IntegrityError):
            with container.store.write() as tx:
                tx.connection.execute(text("UPDATE ingest_preparations SET " + assignment))
    assert read(client, prep)["state"] == "READY"
