"""AI01-20: isolated no-model initialization, real HTTP/store/worker."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from pvi_core.bootstrap.container import build
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters import maintenance
from pvi_core.platform.config import Settings
from services.api.app import create_app
from services.worker.main import run_worker

PATH = "/api/tags/projections/rebuild"


@pytest.fixture
def fresh(tmp_path):
    c = build(
        Settings(data_dir=tmp_path / "data", modules={"taxonomy": True, "collections": True}), initialize=True
    )
    c.store.begin_epoch()
    with TestClient(create_app(c, "test")) as api:
        api.headers["Authorization"] = "Bearer test"
        yield c, api
    c.store.engine.dispose()


def read(api, bid=None):
    r = api.get("/api/tags/projections/readiness", params={"build_id": bid} if bid else {})
    assert r.status_code == 200, r.text
    return r.json()


def body(api):
    r = read(api)
    return dict(
        initialization_schema_version=1,
        mode="CONFIRMED_ONLY",
        expected_context=r["context"],
        context_checksum=r["context_checksum"],
    )


def submit(api, payload, key=None, status=202):
    r = api.post(PATH, json=payload, headers={"Idempotency-Key": key or str(uuid4())})
    assert r.status_code == status, r.text
    return r.json()


def test_ai01_03_04_empty_initialization_no_model_and_no_change(fresh, monkeypatch):
    c, api = fresh

    def forbidden(*a, **k):
        raise AssertionError("no model or original access")

    monkeypatch.setattr(c.taggers, "manifest", forbidden)
    monkeypatch.setattr(c.assets, "original", forbidden)
    r = read(api)
    assert r["status"] == "NEEDS_PREPARATION" and r["members"] == []
    value = submit(api, body(api))
    run_worker(c, once=True)
    ready = read(api, value["build_id"])
    assert ready["status"] == "READY_EMPTY" and ready["build"]["is_current"]
    assert ready["active_source_set_id"] is ready["legacy_profile_id"] is None
    assert ready["projection_format"] == 3
    assert submit(api, body(api), status=200)["outcome"] == "NO_CHANGE"
    with c.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM tag_source_builds")).scalar() == 1
        assert tx.connection.execute(text("SELECT count(*) FROM tag_source_sets")).scalar() == 0
        assert c.store.revision(tx, "prediction") == 0


def test_ai06_07_context_cas_reuse_and_durable_receipt(fresh):
    c, api = fresh
    payload = body(api)
    key = str(uuid4())
    first = submit(api, payload, key)
    assert submit(api, payload, status=200)["outcome"] == "REUSED"
    assert submit(api, payload, key)["job_id"] == first["job_id"]
    run_worker(c, once=True)
    assert submit(api, payload, key) == first
    rejected = api.post(PATH, json=payload, headers={"Idempotency-Key": str(uuid4())})
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "INIT_CONTEXT_CHANGED"
    resolved = api.post(
        "/api/operations/resolve", json=dict(method="POST", path=PATH, idempotency_key=key)
    ).json()
    assert resolved["result"] == first
    assert read(api, first["build_id"])["build"]["is_current"]


@pytest.mark.parametrize(
    "field,value", [("catalog_revision", False), ("taxonomy_revision", 0.0), ("capability_revision", "0")]
)
def test_ai06_strict_guard_types(fresh, field, value):
    _, api = fresh
    payload = body(api)
    payload["expected_context"][field] = value
    payload["context_checksum"] = checksum(payload["expected_context"])
    assert api.post(PATH, json=payload, headers={"Idempotency-Key": str(uuid4())}).status_code == 422


def test_ai13_14_cancel_reprepare_retry_forbidden_and_supersede(fresh):
    c, api = fresh
    initial = submit(api, body(api))
    assert (
        api.post(
            f"/api/jobs/{initial['job_id']}/cancel", json={}, headers={"Idempotency-Key": str(uuid4())}
        ).status_code
        == 200
    )
    retry = api.post(
        f"/api/jobs/{initial['job_id']}/retry", json={}, headers={"Idempotency-Key": str(uuid4())}
    )
    assert retry.status_code == 409
    assert (
        api.get(f"/api/jobs/{initial['job_id']}").json()["available_actions"]["retry"]["reason_code"]
        == "INIT_REPREPARE_REQUIRED"
    )
    new = submit(api, body(api))
    with c.store.write() as tx:
        c.store.bump(tx, "capability")
    run_worker(c, once=True)
    r = read(api, new["build_id"])
    assert not r["current"] and r["build"]["state"] == "SUPERSEDED"


def test_ai18_backup_restore_and_ai16_forged_guard(fresh, tmp_path):
    c, api = fresh
    value = submit(api, body(api))
    maintenance.backup(c.store, c.settings.data_dir, tmp_path / "before")
    run_worker(c, once=True)
    maintenance.backup(c.store, c.settings.data_dir, tmp_path / "after")
    with c.store.write() as tx:
        row = c.source_sets.pub.build(tx, value["build_id"])
        import json

        f = json.loads(row["input_json"])
        f["initialization_guard"]["expected_context"]["store_id"] = "foreign-store"
        f["initialization_guard"]["context_checksum"] = checksum(
            f["initialization_guard"]["expected_context"]
        )
        tx.connection.execute(
            text("UPDATE tag_source_builds SET input_json=:j,checksum=:h WHERE build_id=:i"),
            dict(j=canonical(f), h=checksum(f), i=value["build_id"]),
        )
    assert (
        api.get("/api/tags/projections/readiness", params={"build_id": value["build_id"]}).status_code == 409
    )
    with pytest.raises(PVIError, match="来源集合"):
        maintenance.backup(c.store, c.settings.data_dir, tmp_path / "bad")


@pytest.mark.parametrize("key,bad", [("format_version", 999), ("assets", []), ("concepts", {})])
def test_ai16_rejects_corrupt_legacy_even_with_valid_checksum(fresh, key, bad):
    c, api = fresh
    with c.store.write() as tx:
        c.tag_projection.rebuild(tx)
    run_worker(c, once=True)
    payload = body(api)
    with c.store.write() as tx:
        row = c.tag_governance.projection(tx)
        data = dict(row["data"])
        data[key] = bad
        c.tags.repo.update(
            tx,
            "tag_projections",
            {"projection_id": row["projection_id"]},
            {"data_json": canonical(data), "checksum": checksum(data)},
        )
    assert api.get("/api/tags/projections/readiness").status_code == 409
    assert api.post(PATH, json=payload, headers={"Idempotency-Key": str(uuid4())}).status_code == 409


def test_ai16_default_read_checks_foreign_build_store(fresh):
    c, api = fresh
    v = submit(api, body(api))
    import json

    with c.store.write() as tx:
        row = c.source_sets.pub.build(tx, v["build_id"])
        f = json.loads(row["input_json"])
        ctx = f["initialization_guard"]["expected_context"]
        ctx["store_id"] = "foreign"
        f["initialization_guard"]["context_checksum"] = checksum(ctx)
        c.tags.repo.update(
            tx,
            "tag_source_builds",
            {"build_id": v["build_id"]},
            {"input_json": canonical(f), "checksum": checksum(f)},
        )
    assert api.get("/api/tags/projections/readiness").status_code == 409


@pytest.mark.parametrize("revision", ["catalog", "taxonomy", "source_registry", "capability"])
def test_ai06_all_frozen_watermarks_are_cas_checked(fresh, revision):
    c, api = fresh
    old = body(api)
    with c.store.write() as tx:
        c.store.bump(tx, revision)
    r = api.post(PATH, json=old, headers={"Idempotency-Key": str(uuid4())})
    assert r.status_code == 409 and r.json()["error"]["code"] == "INIT_CONTEXT_CHANGED"
    with c.store.read() as tx:
        assert len(c.source_sets.pub.build_records(tx)) == 0


def test_ai15_module_disabled_and_no_implicit_read_mutations(fresh):
    c, api = fresh
    old = body(api)
    assert read(api)["status"] == "NEEDS_PREPARATION"
    with c.store.read() as tx:
        assert c.jobs.list(tx)["items"] == []
    c.tags.enabled = False
    assert api.get("/api/tags/projections/readiness").status_code == 503
    assert api.post(PATH, json=old, headers={"Idempotency-Key": str(uuid4())}).status_code == 503
    c.tags.enabled = True
    c.collections.enabled = False
    value = submit(api, body(api))
    run_worker(c, once=True)
    assert read(api, value["build_id"])["current"]


def test_ai07_legacy_projection_job_blocks_guarded_initialization(fresh):
    c, api = fresh
    old = body(api)
    with c.store.write() as tx:
        c.tag_projection.rebuild(tx)
    ready = read(api)
    assert ready["reason_code"] == "INIT_BUILD_BUSY"
    assert not ready["available_actions"]["prepare_confirmed"]["allowed"]
    r = api.post(PATH, json=old, headers={"Idempotency-Key": str(uuid4())})
    assert r.status_code == 409 and r.json()["error"]["code"] == "INIT_BUILD_BUSY"


def test_ai17_old_success_is_not_reported_as_current(fresh):
    c, api = fresh
    old = submit(api, body(api))
    run_worker(c, once=True)
    submit(api, {}, status=202)
    run_worker(c, once=True)
    state = read(api, old["build_id"])
    assert state["current"] and not state["build"]["is_current"]
    assert state["build"]["state"] == "SUCCEEDED"


def test_ai18_queued_backup_resumes_without_model(fresh, tmp_path):
    c, api = fresh
    value = submit(api, body(api))
    maintenance.backup(c.store, c.settings.data_dir, tmp_path / "queued-backup")
    maintenance.restore(tmp_path / "queued-backup", tmp_path / "restored")
    restored = build(
        Settings(data_dir=tmp_path / "restored", modules={"taxonomy": True, "collections": True})
    )
    try:
        restored.store.begin_epoch()
        run_worker(restored, once=True)
        with TestClient(create_app(restored, "copy")) as copied:
            copied.headers["Authorization"] = "Bearer copy"
            state = read(copied, value["build_id"])
            assert state["build"]["state"] == "SUPERSEDED" and not state["current"]
            # A new API epoch intentionally changes capability_revision. Never
            # rebind a restored frozen intent; explicitly prepare a fresh one.
            newer = submit(copied, body(copied))
            run_worker(restored, once=True)
            assert read(copied, newer["build_id"])["build"]["is_current"]
    finally:
        restored.store.engine.dispose()


def test_ai14_stopping_worker_keeps_frozen_input_and_can_resume(fresh):
    from threading import Event

    c, api = fresh
    v = submit(api, body(api))
    with c.store.read() as tx:
        old = c.source_sets.pub.build(tx, v["build_id"])["input_json"]
    job = c.jobs.claim("q1-crash-probe")
    stop = Event()
    stop.set()
    c.source_sets.run(job, stop)
    state = read(api, v["build_id"])
    assert not state["current"] and state["build"]["state"] == "QUEUED"
    with c.store.read() as tx:
        assert c.source_sets.pub.build(tx, v["build_id"])["input_json"] == old
    run_worker(c, once=True)
    assert read(api, v["build_id"])["build"]["is_current"]


def test_ai19_old_empty_body_still_builds_v1_and_unrelated_build_is_not_init(fresh):
    c, api = fresh
    old = submit(api, {}, status=202)
    with c.store.read() as tx:
        import json

        assert (
            json.loads(c.source_sets.pub.build(tx, old["build_id"])["input_json"])["build_version"]
            == "source-publication-v1"
        )
    r = api.get("/api/tags/projections/readiness", params={"build_id": old["build_id"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "INIT_BUILD_MISMATCH"


def test_ai08_wrong_hash_unknown_fields_and_wrong_store_rejected(fresh):
    _, api = fresh
    original = body(api)
    for changed in [dict(original, profile_id="no"), dict(original, initialization_schema_version=True)]:
        assert api.post(PATH, json=changed, headers={"Idempotency-Key": str(uuid4())}).status_code == 422
    assert (
        api.post(
            PATH, json=dict(original, context_checksum="0" * 64), headers={"Idempotency-Key": str(uuid4())}
        ).status_code
        == 409
    )
    changed = dict(original, expected_context=dict(original["expected_context"], store_id="other"))
    changed["context_checksum"] = checksum(changed["expected_context"])
    assert api.post(PATH, json=changed, headers={"Idempotency-Key": str(uuid4())}).status_code == 409


def test_ai14_lease_recovery_same_epoch_retains_input(fresh):
    c, api = fresh
    value = submit(api, body(api))
    old = c.jobs.claim("dead-worker")
    assert old["job_id"] == value["job_id"]
    with c.store.write() as tx:
        frozen = c.source_sets.pub.build(tx, value["build_id"])["input_json"]
        tx.connection.execute(text("UPDATE jobs SET lease_until=0 WHERE job_id=:j"), {"j": old["job_id"]})
    run_worker(c, once=True)
    assert read(api, value["build_id"])["build"]["is_current"]
    with c.store.read() as tx:
        assert c.source_sets.pub.build(tx, value["build_id"])["input_json"] == frozen
        assert c.jobs.get(tx, old["job_id"])["attempts"] == 2


@pytest.mark.parametrize("same_key", [False, True])
def test_ai07_concurrent_acceptance_has_one_durable_build(fresh, same_key):
    from concurrent.futures import ThreadPoolExecutor

    c, api = fresh
    data = body(api)
    keys = [str(uuid4()), str(uuid4())]
    if same_key:
        keys[1] = keys[0]

    def send(key):
        response = api.post(PATH, json=data, headers={"Idempotency-Key": key})
        assert response.status_code in (200, 202), response.text
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        values = list(pool.map(send, keys))
    assert len({v["build_id"] for v in values}) == 1
    assert len({v["job_id"] for v in values}) == 1
    with c.store.read() as tx:
        assert len(c.source_sets.pub.build_records(tx)) == 1


@pytest.mark.parametrize("bad_id", [[], {}])
def test_ai16_unhashable_asset_ids_are_domain_errors(fresh, bad_id):
    import json

    c, api = fresh
    value = submit(api, body(api))
    with c.store.write() as tx:
        row = c.source_sets.pub.build(tx, value["build_id"])
        f = json.loads(row["input_json"])
        f["assets"] = [dict(asset_id=bad_id, sha256="0" * 64, imported_at="2026-11-02", hidden=0)]
        f["required"] = f["assets"]
        c.tags.repo.update(
            tx,
            "tag_source_builds",
            {"build_id": value["build_id"]},
            {"input_json": canonical(f), "checksum": checksum(f)},
        )
    r = api.get("/api/tags/projections/readiness", params={"build_id": value["build_id"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "TAG_ARTIFACT_INVALID"


def test_ai18_manifest_v2_declares_reader_without_database_migration(fresh, tmp_path):
    import json

    c, api = fresh
    v = submit(api, body(api))
    # An inline legacy checkpoint needs only the original v2 reader.
    with c.store.write() as tx:
        tx.connection.exec_driver_sql("DELETE FROM tag_source_progress WHERE build_id=?", (v["build_id"],))
        tx.connection.exec_driver_sql("UPDATE tag_source_builds SET chunks_json='[]' WHERE build_id=?", (v["build_id"],))
    maintenance.backup(c.store, c.settings.data_dir, tmp_path / "package")
    manifest = json.loads((tmp_path / "package/manifest.json").read_text())
    assert manifest["format_version"] == 2
    assert manifest["schema"] == {
        "database_revision": SCHEMA_HEAD,
        "required_formats": {"source_publication_build": ["source-publication-v1", "source-publication-v2"]},
    }
    # Old reader's mandatory schema-is-str predicate cannot accept this package.
    assert not isinstance(manifest["schema"], str)
    maintenance.restore(tmp_path / "package", tmp_path / "copy")
    import sqlite3

    with sqlite3.connect(tmp_path / "copy/db/pvi.sqlite3") as db:
        assert db.execute("SELECT build_id FROM tag_source_builds").fetchone()[0] == v["build_id"]


def test_ai18_v2_records_cannot_masquerade_as_manifest_v1(fresh, tmp_path):
    import json

    c, api = fresh
    submit(api, body(api))
    maintenance.backup(c.store, c.settings.data_dir, tmp_path / "package")
    p = tmp_path / "package/manifest.json"
    manifest = json.loads(p.read_text())
    manifest.update(format_version=1, schema=SCHEMA_HEAD)
    p.write_text(json.dumps(manifest))
    with pytest.raises(PVIError) as error:
        maintenance.restore(tmp_path / "package", tmp_path / "forbidden")
    assert error.value.code == "BACKUP_INCOMPATIBLE"
    assert not (tmp_path / "forbidden").exists()
