import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import test_scoped_ingest as s2
import test_scoped_preparations as s1
from sqlalchemy import text

from pvi_core.bootstrap.container import maintenance
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.config import ImagesConfig
from services.worker.main import run_worker


def test_attempt_uses_frozen_pixel_policy_when_current_policy_relaxes(client, container, source):
    old = ImagesConfig(max_bytes=4096, max_pixels=1000)
    container.scopes.images = container.assets.files.limits = old
    _, _, batch = s2.accepted(client, container, source)
    relaxed = ImagesConfig(max_bytes=4096, max_pixels=10000)
    container.scopes.images = container.assets.files.limits = relaxed
    run_worker(container, once=True)
    assert s2.summary(client, batch)["state"] == "FAILED"
    assert client.get("/api/assets").json()["items"] == []


def test_failed_job_with_complete_items_is_not_recovered_as_success(client, container, source, monkeypatch):
    _, _, batch = s2.accepted(client, container, source)
    job = container.jobs.claim("crashed-worker")
    original = container.jobs.finish

    class Crash(BaseException):
        pass

    def crash(*args, **kwargs):
        raise Crash()

    monkeypatch.setattr(container.jobs, "finish", crash)
    with pytest.raises(Crash):
        container.scoped_ingest.run(job, threading.Event())
    monkeypatch.setattr(container.jobs, "finish", original)
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE jobs SET lease_until=0,attempts=99 WHERE job_id=:j"), {"j": job["job_id"]}
        )
    assert container.jobs.claim("reaper") is None
    container.scoped_ingest.reconcile()
    data = s2.summary(client, batch)
    assert data["state"] == "PARTIAL"
    assert data["error_code"] == "JOB_FAILED_WITHOUT_DETAIL"


def test_backup_rejects_orphan_attempt_not_in_current_chain(client, container, source, tmp_path):
    _, _, batch = s2.accepted(client, container, source)
    run_worker(container, once=True)
    with container.store.write() as tx:
        b = container.scopes.batch(tx, batch["batch_id"])
        a = container.scopes.attempt(tx, b["current_attempt_id"])
        prep = container.scopes.preparation(tx, b["preparation_id"])
        job = container.jobs.submit_scope_execution(tx, prep["library_id"], {"batch_id": b["batch_id"]})
        tx.connection.execute(
            text("INSERT INTO ingest_attempts VALUES(:i,:b,:j,:p,:r,:l,:t)"),
            {
                "i": uid(),
                "b": b["batch_id"],
                "j": job["job_id"],
                "p": a["attempt_id"],
                "r": a["library_revision"],
                "l": canonical(a["decode_limits"]),
                "t": a["created_at"],
            },
        )
    with pytest.raises(PVIError) as exc:
        maintenance().backup(container.store, container.settings.data_dir, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"


def test_backup_rejects_historical_result_omitting_committed_items(client, container, source, tmp_path):
    (source / "bad.png").write_bytes(b"synthetic invalid image")
    _, _, batch = s2.accepted(client, container, source)
    run_worker(container, once=True)
    before = s2.summary(client, batch)
    s1.post(
        client,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": before["revision"]},
        "retry",
    )
    run_worker(container, once=True)
    with container.store.write() as tx:
        row = (
            tx.connection.execute(
                text("SELECT * FROM ingest_results WHERE result_id=:r"), {"r": before["result_id"]}
            )
            .mappings()
            .one()
        )
        data = json.loads(row["data_json"])
        data.update(state="FAILED", items=[], counts={"succeeded": 0, "failed": 0, "unique_assets": 0})
        digest = checksum(data)
        trigger = tx.connection.execute(
            text("SELECT sql FROM sqlite_master WHERE name='immutable_ingest_results_update'")
        ).scalar()
        tx.connection.execute(text("DROP TRIGGER immutable_ingest_results_update"))
        tx.connection.execute(
            text("UPDATE ingest_results SET result_id=:n,checksum=:n,data_json=:d WHERE result_id=:o"),
            {"n": digest, "d": canonical(data), "o": before["result_id"]},
        )
        tx.connection.execute(text(trigger))
    with pytest.raises(PVIError) as exc:
        maintenance().backup(container.store, container.settings.data_dir, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"


@pytest.mark.parametrize("same_key", [True, False])
def test_parallel_http_accept_is_once_and_bound_to_receipt(client, container, source, same_key):
    library = s1.register(client, source)
    prep = s1.prepare(client, library)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    body = {
        "preparation_id": prep["preparation_id"],
        "expected_revision": ready["revision"],
        "manifest_hash": ready["manifest_hash"],
    }
    keys = ["first", "first" if same_key else "second"]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda key: s1.post(client, "/api/ingest/batches", body, key), keys))
    assert sorted(r.status_code for r in results) == ([202, 202] if same_key else [202, 409])
    if same_key:
        assert results[0].json() == results[1].json()
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM ingest_batches")).scalar() == 1
        assert tx.connection.execute(text("SELECT count(*) FROM ingest_attempts")).scalar() == 1


def test_one_failed_reconciliation_does_not_abort_other_batches(client, container, source, monkeypatch):
    _, _, batch = s2.accepted(client, container, source)
    with container.store.write() as tx:
        container.jobs.cancel(tx, batch["job_id"])

    # Prepare a second batch directly, so the first pending recovery is not settled by run_worker.
    with container.store.read() as tx:
        lib = container.assets.libraries(tx)[0]
    second_prep = s1.prepare(client, lib, key="second-prepare")
    preparing = container.jobs.claim("prepare-only")
    container.scopes.run(preparing, threading.Event())
    ready = s1.read(client, second_prep)
    second = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": second_prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "second-accept",
    ).json()
    with container.store.write() as tx:
        container.jobs.cancel(tx, second["job_id"])
    original = container.scoped_ingest.settle
    calls = []

    def damaged(tx, identity):
        calls.append(identity)
        if identity == batch["batch_id"]:
            raise PVIError("RESULT_MANIFEST_CORRUPT", "synthetic damaged result", 409)
        return original(tx, identity)

    monkeypatch.setattr(container.scoped_ingest, "settle", damaged)
    container.scoped_ingest.reconcile()
    assert s2.summary(client, second)["result_current"]
    assert s2.summary(client, batch)["result_id"] is None
    container.scoped_ingest.reconcile()
    assert calls.count(batch["batch_id"]) == 1


@pytest.mark.parametrize("failure", ["unsafe_path", "write_denied"])
def test_cache_failure_does_not_invalidate_unchanged_registered_source(
    client, container, source, monkeypatch, failure
):
    lib = s1.register(client, source)
    s1.post(client, "/api/libraries/scan", {"library_id": lib["library_id"]}, "full")
    run_worker(container, once=True)
    prep = s1.prepare(client, lib)
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    batch = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "accept",
    ).json()

    thumbnails = container.settings.data_dir / "thumbnails"
    with container.store.read() as tx:
        ref = tx.connection.execute(text("SELECT thumbnail_ref FROM assets")).scalar_one()
    (thumbnails / ref).unlink()  # Force the unchanged image to repair its generated thumbnail.
    if failure == "unsafe_path":
        from pvi_core.assets.adapters import scope_files

        original_guard = scope_files.directory_guard

        def cache_guard(path):
            if path == thumbnails:
                raise PVIError("ROOT_POLICY_VIOLATION", "synthetic unsafe thumbnail directory", 409)
            return original_guard(path)

        monkeypatch.setattr(scope_files, "directory_guard", cache_guard)
    else:
        from PIL import Image

        def denied(*args, **kwargs):
            raise PermissionError(13, "synthetic cache permission failure")

        monkeypatch.setattr(Image.Image, "save", denied)
    run_worker(container, once=True)
    assert s2.summary(client, batch)["error_code"] == "CACHE_STORAGE_INVALID"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT status FROM asset_files")).scalar() == "AVAILABLE"


def test_missing_attempt_never_unlocks_auto(client, container, source):
    _, _, batch = s2.accepted(client, container, source)
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE ingest_batches SET current_attempt_id='missing' WHERE batch_id=:b"),
            {"b": batch["batch_id"]},
        )
    with container.store.read() as tx, pytest.raises(PVIError) as exc:
        container.scoped_ingest.guard_auto_enable(tx)
    assert exc.value.code == "SCOPE_BATCH_BUSY"
    container.scoped_ingest.reconcile()  # Corruption remains visible, but does not kill the worker.


def test_result_read_rejects_identity_corruption_as_structured_error(client, container, source):
    _, _, batch = s2.accepted(client, container, source)
    run_worker(container, once=True)
    ready = s2.summary(client, batch)
    with container.store.write() as tx:
        trigger = tx.connection.execute(
            text("SELECT sql FROM sqlite_master WHERE name='immutable_ingest_results_update'")
        ).scalar()
        tx.connection.execute(text("DROP TRIGGER immutable_ingest_results_update"))
        tx.connection.execute(
            text("UPDATE ingest_results SET data_json='{}',checksum=:h"), {"h": checksum({})}
        )
        tx.connection.execute(text(trigger))
    response = client.get(f"/api/ingest/batches/{batch['batch_id']}/results/{ready['result_id']}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "RESULT_MANIFEST_CORRUPT"


def test_active_batch_cannot_reference_another_batches_snapshot(client, container, source, tmp_path):
    lib, _, first = s2.accepted(client, container, source)
    run_worker(container, once=True)
    snapshot = s2.summary(client, first)["result_id"]
    prep = s1.prepare(client, lib, key="second-prepare")
    run_worker(container, once=True)
    ready = s1.read(client, prep)
    second = s1.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
        },
        "second-accept",
    ).json()
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE ingest_batches SET result_id=:r WHERE batch_id=:b"),
            {"r": snapshot, "b": second["batch_id"]},
        )
    assert client.get(f"/api/ingest/batches/{second['batch_id']}").status_code == 409
    with pytest.raises(PVIError) as exc:
        maintenance().backup(container.store, container.settings.data_dir, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"


@pytest.mark.parametrize(
    "bad_limits",
    [
        {},
        {"max_bytes": 4096, "max_pixels": "unlimited", "thumbnail_size": 512},
        {"max_bytes": 4096, "max_pixels": 10000, "thumbnail_size": 512, "unknown": True},
    ],
)
def test_invalid_frozen_decode_record_rejected_before_restore(
    client, container, source, tmp_path, bad_limits
):
    _, _, batch = s2.accepted(client, container, source)
    with container.store.write() as tx:
        trigger = tx.connection.execute(
            text("SELECT sql FROM sqlite_master WHERE name='immutable_ingest_attempts_update'")
        ).scalar()
        tx.connection.execute(text("DROP TRIGGER immutable_ingest_attempts_update"))
        tx.connection.execute(
            text("UPDATE ingest_attempts SET decode_limits_json=:d"), {"d": canonical(bad_limits)}
        )
        tx.connection.execute(text(trigger))
    response = client.get(f"/api/ingest/batches/{batch['batch_id']}")
    assert response.status_code == 409 and response.json()["error"]["code"] == "EXECUTION_RECORD_INVALID"
    with pytest.raises(PVIError) as exc:
        maintenance().backup(container.store, container.settings.data_dir, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"
