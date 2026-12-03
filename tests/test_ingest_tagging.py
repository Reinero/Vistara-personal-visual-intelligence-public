# ruff: noqa: F811
import json
from pathlib import Path

import pytest
import test_scoped_preparations as s1
from PIL import Image
from sqlalchemy import text
from test_auto_tags import tagged  # noqa: F401
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import opened, registered, sealed  # noqa: F401
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401
from test_tag_projection import projected  # noqa: F401

from pvi_core.kernel.types import uid
from services.worker.main import run_worker


def intake(case, mode="IMPORT_AND_TAGS", filename="fresh.png", review_sources=None):
    c, api, *_ = case
    with c.store.read() as tx:
        lib = c.assets.libraries(tx)[0]
    Image.new("RGB", (39, 43), "purple").save(Path(lib["root"]) / filename)
    prep = s1.prepare(api, lib, {"include": [{"relative_path": filename, "kind": "FILE"}]}, uid())
    drain(c)
    ready = s1.read(api, prep)
    context = api.get("/api/ingest/source-context").json()
    body = dict(
        preparation_id=prep["preparation_id"],
        expected_revision=ready["revision"],
        manifest_hash=ready["manifest_hash"],
        mode=mode,
    )
    if mode == "IMPORT_AND_TAGS":
        body["expected_source_context"] = context
        if review_sources is not None:
            cost = s1.post(
                api,
                "/api/ingest/preparations/" + prep["preparation_id"] + "/estimate",
                {"source_ids": review_sources},
            )
            assert cost.status_code == 200, cost.text
            assert cost.json()["new"] == 1 and cost.json()["existing"] == 0
            assert all(m["inference"] == 1 and not m["reusable"] for m in cost.json()["members"])
            body["expected_source_context"] = cost.json()["context"]
    key = uid()
    response = s1.post(api, "/api/ingest/batches", body, key)
    assert response.status_code == 202, response.text
    return response.json(), body, key


def view(case, batch):
    return case[1].get(f"/api/ingest/batches/{batch['batch_id']}").json()


@pytest.mark.parametrize("member_count", [1, 2])
def test_workstation_defers_publication_until_review(dual, member_count, tmp_path):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    old = api.get("/api/tags/source-set-state").json()["projection_id"]
    context = api.get("/api/ingest/source-context").json()
    sources = [m["source_id"] for m in context["members"][:member_count]]
    batch, _, _ = intake(dual, review_sources=sources)
    drain(c)
    completed = view(dual, batch)
    assert completed["tagging_state"] == completed["state"] == "SUCCEEDED"
    assert completed["publication_state"] == "NOT_REQUESTED"
    assert {m["source_id"] for m in completed["source_progress"]} == set(sources)
    assert api.get("/api/tags/source-set-state").json()["projection_id"] == old
    path = "/api/ingest/batches/" + batch["batch_id"]
    review = api.post(path + "/publish-preview", json={}).json()
    assert review["coverage"]["ready_pairs"] == member_count
    assert s1.post(api, path + "/publish", {"review": "0" * 64}, uid()).status_code == 409
    assert s1.post(api, path + "/publish", {"review": review["review"]}, uid()).status_code == 202
    drain(c)
    assert view(dual, batch)["publication_state"] == "CURRENT"
    from pvi_core.platform.adapters.maintenance import backup, restore

    package = tmp_path / "workstation-backup"
    backup(c.store, c.settings.data_dir, package)
    restore(package, tmp_path / "workstation-restored")


def test_dual_intake_only_frozen_successes_and_publication(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, body, key = intake(dual)
    with c.store.read() as tx:
        root = Path(c.assets.libraries(tx)[0]["root"])
    Image.new("RGB", (9, 9)).save(root / "unselected.png")
    assert s1.post(api, "/api/ingest/batches", body, key).json() == batch
    drain(c)
    result = view(dual, batch)
    assert result["state"] == "SUCCEEDED", result
    assert result["publication_state"] == "CURRENT"
    assert len(result["source_progress"]) == 2
    assert all(m["total_pairs"] == m["succeeded_pairs"] == 1 for m in result["source_progress"])
    assert result["counts"]["succeeded"] == 1


def test_import_only_then_explicit_tag_and_stale_tab(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual, "IMPORT_ONLY")
    drain(c)
    result = view(dual, batch)
    assert result["tagging_state"] == "NOT_PLANNED"
    body = dict(
        expected_revision=result["revision"],
        expected_source_context=api.get("/api/ingest/source-context").json(),
    )
    route = f"/api/ingest/batches/{batch['batch_id']}/tag"
    first = s1.post(api, route, body, "tag")
    assert first.status_code == 202, first.text
    assert s1.post(api, route, body, "tag").json() == first.json()
    assert s1.post(api, route, body, "other-tab").status_code == 409
    run_worker(c, once=True)
    drain(c)
    assert view(dual, batch)["publication_state"] == "CURRENT"


def test_cancel_before_handoff_never_queues_predictions(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.read() as tx:
        before = tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar()
    batch, _, _ = intake(dual)
    result = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/cancel",
        {"expected_revision": batch["revision"]},
        "cancel",
    )
    assert result.status_code == 200, result.text
    drain(c)
    with c.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar() == before
    assert view(dual, batch)["state"] == "CANCELLED"


def register_protected(tx, assets):
    from pvi_core.evaluation.annotation import digest

    data = dict(
        format_version=1,
        assets=assets,
        queries=[{"text": "synthetic protected query", "intent_id": "held", "language": "en"}],
        material_keys=[],
    )
    tx.connection.execute(
        text(
            "INSERT INTO retrieval_batches(batch_id,manifest_json,checksum,asset_count,query_count,created_at) VALUES(:i,:d,:h,:n,1,'synthetic')"
        ),
        {"i": uid(), "d": json.dumps(data), "h": digest(data), "n": len(assets)},
    )


def test_registered_test_identity_excluded_without_consuming_or_predicting(dual, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    original = c.ingest_tagging.protection.blocked
    registered = False

    def protect(tx, assets):
        nonlocal registered
        if assets and not registered:
            register_protected(tx, assets)
            registered = True
        return original(tx, assets)

    monkeypatch.setattr(c.ingest_tagging.protection, "blocked", protect)
    batch, _, _ = intake(dual)
    with c.store.read() as tx:
        before = tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar()
    drain(c)
    result = view(dual, batch)
    assert result["state"] == "PARTIAL"
    assert result["tag_exclusions"][0]["reason"] == "PROTECTED_EVALUATION_ASSET"
    with c.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar() == before
        for table in ("retrieval_consumptions", "retrieval_batch_uses", "retrieval_material_uses"):
            assert tx.connection.execute(text("SELECT count(*) FROM " + table)).scalar() == 0


def test_protection_rechecked_after_queue_even_evaluation_disabled(dual, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    run_worker(c, once=True)
    with c.store.write() as tx:
        intent = c.scopes.intent(tx, batch_id=batch["batch_id"])
        h = c.scopes.handoff(tx, intent["current_handoff_id"])
        register_protected(tx, h["pool"]["eligible"])
    c.annotations.enabled = False
    c.evaluation.compute = False
    monkeypatch.setattr(
        c.tagging, "factory", lambda m: pytest.fail("protected asset must not reach predictor")
    )
    drain(c)
    result = view(dual, batch)
    assert result["state"] == "PARTIAL"
    assert all(m["failed_pairs"] == 1 for m in result["source_progress"])


def test_legacy_singleton_keeps_projection_format(projected):
    case, _ = projected
    c, api, *_ = case
    context = api.get("/api/ingest/source-context").json()
    assert context["mode"] == "LEGACY_SINGLETON"
    batch, _, _ = intake(case)
    drain(c)
    result = view(case, batch)
    assert result["publication_state"] == "CURRENT", result
    with c.store.read() as tx:
        assert c.tag_governance.projection(tx).get("format_version") != 3


def test_running_cancel_blocks_auto_until_ack_and_batch_retry_owns_jobs(dual):
    from threading import Event

    from pvi_core.kernel.types import PVIError

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    run_worker(c, once=True)
    held = c.jobs.claim("held-synthetic-worker")
    current = view(dual, batch)
    cancelled = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/cancel",
        {"expected_revision": current["revision"]},
        "cancel-tags",
    )
    assert cancelled.status_code == 200, cancelled.text
    with c.store.read() as tx, pytest.raises(PVIError):
        c.scoped_ingest.guard_auto_enable(tx)
    c.tagging.run(held, Event())
    drain(c)
    result = view(dual, batch)
    assert result["tagging_state"] == "CANCELLED"
    assert s1.post(api, f"/api/jobs/{held['job_id']}/retry", {}, "bypass").status_code == 409
    retry = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": result["revision"]},
        "retry-tags",
    )
    assert retry.status_code == 202, retry.text
    drain(c)
    assert view(dual, batch)["publication_state"] == "CURRENT"


def test_handoff_registration_failure_rolls_back_source_jobs_and_retries(dual, monkeypatch):
    from pvi_core.kernel.types import PVIError

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    with c.store.read() as tx:
        before = tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar()
    original = c.scopes.link_handoff

    def fail(*args, **kwargs):
        raise PVIError("INJECTED", "synthetic link failure", 409)

    monkeypatch.setattr(c.scopes, "link_handoff", fail)
    run_worker(c, once=True)
    with c.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar() == before
    result = view(dual, batch)
    assert result["ingest_state"] == "SUCCEEDED" and result["tagging_state"] == "FAILED"
    monkeypatch.setattr(c.scopes, "link_handoff", original)
    response = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": result["revision"]},
        "retry-link",
    )
    assert response.status_code == 202, response.text
    run_worker(c, once=True)
    drain(c)
    assert view(dual, batch)["state"] == "SUCCEEDED"


def test_new_activation_makes_old_running_group_cache_only(dual, monkeypatch):
    from threading import Event

    c, api, _, ids, sid, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    run_worker(c, once=True)
    held = [c.jobs.claim("held-one"), c.jobs.claim("held-two")]
    selected = api.post(f"/api/tags/source-sets/{sid}/preview", json={"asset_ids": ids}).json()
    queued = s1.post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        {
            "selection_id": selected["selection_id"],
            "expected_activation_revision": selected["activation_revision"],
            "expected_projection_id": selected["expected_projection_id"],
            "confirm_partial": False,
        },
        "activate-again",
    )
    assert queued.status_code == 202, queued.text
    publication = c.jobs.claim("publish-current")
    c.source_sets.run(publication, Event())
    with c.store.read() as tx:
        pointer = c.tags.sources.pointer(tx)
    for job in held:
        c.tagging.run(job, Event())
    c.ingest_tagging.reconcile()
    result = view(dual, batch)
    assert result["publication_state"] == "STALE_CONTEXT"
    assert result["available_actions"]["retry"] == {"allowed": False, "reason_code": "SOURCE_CONTEXT_STALE"}
    with c.store.read() as tx:
        assert c.tags.sources.pointer(tx)["projection_id"] == pointer["projection_id"]
    assert (
        s1.post(
            api,
            f"/api/ingest/batches/{batch['batch_id']}/retry",
            {"expected_revision": result["revision"]},
            "stale-retry",
        ).status_code
        == 409
    )
    monkeypatch.setattr(c.tagging, "factory", lambda m: pytest.fail("complete outputs should be reused"))
    tagged_now = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/tag",
        {
            "expected_revision": result["revision"],
            "expected_source_context": api.get("/api/ingest/source-context").json(),
        },
        "new-context",
    )
    assert tagged_now.status_code == 202, tagged_now.text
    run_worker(c, once=True)
    drain(c)
    final = view(dual, batch)
    assert final["publication_state"] == "CURRENT", final
    assert all(m["reused_pairs"] == 1 for m in final["source_progress"])


def test_restore_pending_handoff_and_completed_group(dual, tmp_path):
    from pvi_core.bootstrap.container import build, maintenance

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    # Execute just the fixed scan, leaving a durable WAITING handoff with no transient preview token.
    job = c.jobs.claim("scan-only")
    from threading import Event

    c.scoped_ingest.run(job, Event())
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "pending-backup")
    maintenance().restore(tmp_path / "pending-backup", tmp_path / "restored-handoff")
    restored = build(
        c.settings.model_copy(update={"data_dir": tmp_path / "restored-handoff"}),
        tagger_factory=c.tagging.factory,
    )
    try:
        run_worker(restored, once=True)
        drain(restored)
        with restored.store.read() as tx:
            assert restored.scoped_ingest.summary(tx, batch["batch_id"])["state"] == "SUCCEEDED"
        maintenance().backup(restored.store, restored.settings.data_dir, tmp_path / "completed-backup")
        maintenance().restore(tmp_path / "completed-backup", tmp_path / "completed-restore")
    finally:
        restored.store.engine.dispose()


def test_same_asset_in_two_batches_never_shares_cancelled_jobs(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    first, _, _ = intake(dual, filename="copy-one.png")
    drain(c)
    one = view(dual, first)
    second, _, _ = intake(dual, filename="copy-two.png")
    drain(c)
    two = view(dual, second)
    assert one["state"] == two["state"] == "SUCCEEDED"
    assert {m["job_id"] for m in one["source_progress"]}.isdisjoint(
        m["job_id"] for m in two["source_progress"]
    )
    assert all(m["reused_pairs"] == 1 for m in two["source_progress"])
    assert (
        s1.post(
            api,
            f"/api/ingest/batches/{second['batch_id']}/retry",
            {"expected_revision": two["revision"]},
            "done-retry",
        ).status_code
        == 409
    )


def test_publication_failure_is_terminal_and_explicit_retry_does_not_repredict(dual, monkeypatch):
    from pvi_core.kernel.types import PVIError

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    original = c.source_sets.pub.commit

    def fail(*args, **kwargs):
        raise PVIError("SYNTHETIC_PUBLICATION_FAILURE", "injected publish failure", 409)

    monkeypatch.setattr(c.source_sets.pub, "commit", fail)
    batch, _, _ = intake(dual)
    drain(c)
    current = view(dual, batch)
    assert current["state"] == "PARTIAL" and current["publication_state"] != "CURRENT"
    with c.store.read() as tx:
        before = tx.connection.execute(text("SELECT count(*) FROM tag_source_builds")).scalar()
    for _ in range(3):
        run_worker(c, once=True)
    with c.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM tag_source_builds")).scalar() == before
    monkeypatch.setattr(c.source_sets.pub, "commit", original)
    monkeypatch.setattr(c.tagging, "factory", lambda m: pytest.fail("retry must reuse completed outputs"))
    response = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": current["revision"]},
        "recover-publish",
    )
    assert response.status_code == 202, response.text
    run_worker(c, once=True)
    drain(c)
    assert view(dual, batch)["publication_state"] == "CURRENT"


def test_new_test_reservation_during_compute_prevents_output_commit(dual, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    run_worker(c, once=True)
    original_factory = c.tagging.factory

    class Predictor:
        def __init__(self, model):
            self.inner = original_factory(model)

        def predict(self, raw):
            result = self.inner.predict(raw)
            with c.store.write() as tx:
                intent = c.scopes.intent(tx, batch_id=batch["batch_id"])
                h = c.scopes.handoff(tx, intent["current_handoff_id"])
                register_protected(tx, h["pool"]["eligible"])
            return result

        def close(self):
            if hasattr(self.inner, "close"):
                self.inner.close()

    monkeypatch.setattr(c.tagging, "factory", Predictor)
    drain(c)
    result = view(dual, batch)
    assert result["state"] == "PARTIAL"
    with c.store.read() as tx:
        intent = c.scopes.intent(tx, batch_id=batch["batch_id"])
        aid = c.scopes.handoff(tx, intent["current_handoff_id"])["pool"]["eligible"][0]["asset_id"]
        assert (
            tx.connection.execute(
                text("SELECT count(*) FROM tag_prediction_artifacts WHERE asset_id=:a"), {"a": aid}
            ).scalar()
            == 0
        )
        assert tx.connection.execute(text("SELECT count(*) FROM retrieval_consumptions")).scalar() == 0


def test_taxonomy_disabled_keeps_receipt_and_batch_metadata(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, body, key = intake(dual)
    run_worker(c, once=True)
    c.tags.enabled = False
    assert s1.post(api, "/api/ingest/batches", body, key).json() == batch
    drain(c)
    result = view(dual, batch)
    assert result["ingest_state"] == "SUCCEEDED" and result["state"] == "PARTIAL"
    assert result["publication_state"] == "FAILED"
    assert result["available_actions"]["retry"] == {"allowed": False, "reason_code": "CAPABILITY_DISABLED"}
    c.tags.enabled = True
    retry = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": result["revision"]},
        "enabled-retry",
    )
    assert retry.status_code == 202, retry.text
    run_worker(c, once=True)
    drain(c)
    assert view(dual, batch)["state"] == "SUCCEEDED"


@pytest.mark.parametrize("damage", ["missing_link", "wrong_pool", "missing_trigger"])
def test_backup_rejects_broken_handoff_graph(dual, tmp_path, damage):
    import hashlib
    import sqlite3

    from pvi_core.bootstrap.container import maintenance
    from pvi_core.kernel.types import PVIError

    c, *_ = dual
    predict(dual)
    activate(dual)
    intake(dual)
    drain(c)
    path = tmp_path / "backup"
    maintenance().backup(c.store, c.settings.data_dir, path)
    dbpath = path / "pvi.sqlite3"
    with sqlite3.connect(dbpath) as db:
        if damage == "missing_link":
            db.execute("DROP TRIGGER keep_ingest_handoff_groups")
            db.execute("DELETE FROM ingest_handoff_groups")
        elif damage == "wrong_pool":
            db.execute("DROP TRIGGER immutable_ingest_handoff")
            db.execute("UPDATE ingest_handoffs SET pool_json='{}'")
        else:
            db.execute("DROP TRIGGER immutable_ingest_intent")
    manifest = path / "manifest.json"
    contents = json.loads(manifest.read_text())
    contents["files"]["pvi.sqlite3"] = hashlib.sha256(dbpath.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(contents))
    with pytest.raises(PVIError) as exc:
        maintenance().restore(path, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"


def test_source_context_rejects_boolean_revision(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual, "IMPORT_ONLY")
    drain(c)
    context = api.get("/api/ingest/source-context").json()
    context["activation_revision"] = True
    result = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/tag",
        {"expected_revision": view(dual, batch)["revision"], "expected_source_context": context},
        "bad-context",
    )
    assert result.status_code == 422


def test_partial_source_failure_retries_only_failed_source(dual, monkeypatch, tmp_path):
    from pvi_core.kernel.types import PVIError

    c, api, profiles, *_ = dual
    predict(dual)
    activate(dual)
    original = c.tagging.factory
    with c.store.read() as tx:
        bad = c.taggers.manifest(tx, profiles[1]["fingerprint"])["tagger_id"]

    def fail_one(model):
        if model["tagger_id"] == bad:
            raise PVIError("SYNTHETIC_MODEL_FAILURE", "synthetic source failure", 409)
        return original(model)

    monkeypatch.setattr(c.tagging, "factory", fail_one)
    batch, _, _ = intake(dual)
    drain(c)
    before = view(dual, batch)
    assert before["state"] == "PARTIAL"
    successful = next(m for m in before["source_progress"] if m["state"] == "SUCCEEDED")
    failed = next(m for m in before["source_progress"] if m["state"] == "FAILED")
    assert failed["error_code"] == "TAG_ITEMS_FAILED"
    assert successful["error_code"] is None
    assert "message" not in failed  # Do not expose arbitrary model exception text on the batch page.
    detail = api.get(f"/api/tags/prediction-runs/{failed['run_id']}")
    assert detail.status_code == 200
    assert detail.json()["job_id"] == failed["job_id"]
    failures = api.get(f"/api/jobs/{failed['job_id']}/items?state=FAILED&state=SKIPPED").json()
    assert len(failures["items"]) == 1
    assert failures["items"][0]["error_code"] == "SYNTHETIC_MODEL_FAILURE"

    def only_failed(model):
        assert model["tagger_id"] == bad, "successful source must not run inference twice"
        return original(model)

    monkeypatch.setattr(c.tagging, "factory", only_failed)
    response = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": before["revision"]},
        "source-retry",
    )
    assert response.status_code == 202, response.text
    drain(c)
    after = view(dual, batch)
    assert after["state"] == "SUCCEEDED", after
    assert all(m["error_code"] is None for m in after["source_progress"])
    assert (
        next(m for m in after["source_progress"] if m["source_id"] == successful["source_id"])["job_id"]
        == successful["job_id"]
    )
    from pvi_core.bootstrap.container import maintenance

    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "retry-history-backup")
    maintenance().restore(tmp_path / "retry-history-backup", tmp_path / "retry-history-restore")


def test_opened_test_workspace_protects_only_its_assets(sealed):
    c, api, *_ = sealed
    _, plan = registered(sealed)
    opened(api, plan)
    c.annotations.enabled = False
    c.evaluation.compute = False
    with c.store.read() as tx:
        assets = c.assets.tag_snapshot(tx)
        blocked = c.ingest_tagging.protection.blocked(tx, assets)
        assert len(blocked) == 1
        assert len(assets) > len(blocked)
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []


def test_corrupt_handoff_does_not_stop_other_work(dual, monkeypatch):
    from pvi_core.kernel.types import PVIError

    c, *_ = dual
    predict(dual)
    activate(dual)
    first, _, _ = intake(dual)
    drain(c)
    bad = view(dual, first)["handoff_id"]
    second, _, _ = intake(dual, filename="second.png")
    with c.store.write() as tx:
        c.scopes.update_handoff(tx, bad, state="WAITING")
    original = c.scopes.handoff
    calls = []

    def broken(tx, hid):
        if hid == bad:
            calls.append(hid)
            raise PVIError("HANDOFF_CORRUPT", "synthetic damaged handoff", 409)
        return original(tx, hid)

    monkeypatch.setattr(c.scopes, "handoff", broken)
    run_worker(c, once=True)
    drain(c)
    assert view(dual, second)["state"] == "SUCCEEDED"
    assert len(calls) <= 2, "bad record recovery must back off, not spin in every worker tick"


def test_cancel_keeps_partial_publication_fact_and_tracks_staleness(dual):
    from threading import Event

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    run_worker(c, once=True)
    job = c.jobs.claim("one-source-only")
    c.tagging.run(job, Event())
    before = view(dual, batch)
    response = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/cancel",
        {"expected_revision": before["revision"]},
        "cancel-partial",
    )
    assert response.status_code == 200, response.text
    result = view(dual, batch)
    assert result["publication_state"] == "PARTIAL_COVERAGE", result
    activate(dual)
    assert view(dual, batch)["publication_state"] == "STALE_CONTEXT"


def test_scan_retry_supersedes_waiting_handoff(dual):
    """A partial scan can be retried before its first handoff has dispatched."""
    from threading import Event

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    # Cancel the claimed scan after importing its item but before final settlement.
    job = c.jobs.claim("scan-only")
    original = c.scoped_ingest.finish

    def partial(tx, b, attempt, state, prep, code=None):
        original(tx, b, attempt, state, prep, "SYNTHETIC_INTERRUPTION")

    from unittest.mock import patch

    with patch.object(c.scoped_ingest, "finish", partial):
        c.scoped_ingest.run(job, Event())
    # The execution job must also be retryable, as for an interrupted worker.
    with c.store.write() as tx:
        tx.connection.execute(text("UPDATE jobs SET state='PARTIAL' WHERE job_id=:j"), {"j": job["job_id"]})
    old = view(dual, batch)
    assert old["ingest_state"] == "PARTIAL"
    response = s1.post(
        api,
        f"/api/ingest/batches/{batch['batch_id']}/retry",
        {"expected_revision": old["revision"]},
        "scan-retry",
    )
    assert response.status_code == 202, response.text
    # The old WAITING handoff must never start while scan attempt two owns the intent.
    c.ingest_tagging.reconcile()
    with c.store.read() as tx:
        assert c.scopes.handoff(tx, old["handoff_id"])["group_id"] is None
    drain(c)
    assert view(dual, batch)["state"] == "SUCCEEDED"


@pytest.mark.parametrize(
    "damage", ["orphan_group", "group_context", "publication_activation", "negative_watermark"]
)
def test_backup_validates_handoff_semantics_with_checksums_intact(dual, tmp_path, monkeypatch, damage):
    import hashlib
    import sqlite3

    from pvi_core.bootstrap.container import maintenance
    from pvi_core.kernel.tag_types import canonical, checksum
    from pvi_core.kernel.types import PVIError

    c, *_ = dual
    predict(dual)
    activate(dual)
    # Require a separate publication job so its immutable context is tested too.
    monkeypatch.setattr(c.tagging, "on_publish", lambda *args: False)
    batch, _, _ = intake(dual)
    drain(c)
    current = view(dual, batch)
    assert current["state"] == "SUCCEEDED"
    path = tmp_path / "semantic-backup"
    maintenance().backup(c.store, c.settings.data_dir, path)
    dbpath = path / "pvi.sqlite3"
    with sqlite3.connect(dbpath) as db:
        # Restore every trigger after injecting damage; missing triggers must not mask the gap.
        triggers = list(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        for name, _ in triggers:
            db.execute(f'DROP TRIGGER "{name}"')
        if damage == "orphan_group":
            db.execute("DELETE FROM ingest_handoff_groups")
            db.execute("UPDATE ingest_handoffs SET group_id=NULL")
        elif damage == "negative_watermark":
            db.execute("UPDATE ingest_handoffs SET target_watermark=-1")
        elif damage == "group_context":
            gid = current["prediction_group_id"]
            data = json.loads(
                db.execute(
                    "SELECT data_json FROM tag_source_prediction_groups WHERE group_id=?", (gid,)
                ).fetchone()[0]
            )
            data["publication_context"]["activation_revision"] += 1
            db.execute(
                "UPDATE tag_source_prediction_groups SET data_json=?,checksum=? WHERE group_id=?",
                (canonical(data), checksum(data), gid),
            )
        else:
            jid = current["publication_job_id"]
            data = json.loads(
                db.execute("SELECT input_json FROM tag_source_builds WHERE job_id=?", (jid,)).fetchone()[0]
            )
            data["activate"] = True
            db.execute(
                "UPDATE tag_source_builds SET input_json=?,checksum=? WHERE job_id=?",
                (canonical(data), checksum(data), jid),
            )
        for _, sql in triggers:
            db.execute(sql)
    manifest = path / "manifest.json"
    contents = json.loads(manifest.read_text())
    contents["files"]["pvi.sqlite3"] = hashlib.sha256(dbpath.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(contents))
    with pytest.raises(PVIError) as exc:
        maintenance().restore(path, tmp_path / "rejected-semantic")
    assert exc.value.code == "BACKUP_CORRUPT"


def test_test_identity_guard_fails_closed_on_broken_plan_link(sealed):
    from pvi_core.kernel.types import PVIError

    c, api, *_ = sealed
    _, plan = registered(sealed)
    project = opened(api, plan)
    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE annotation_projects SET source_json=:s WHERE project_id=:p"),
            {"s": json.dumps({"plan_id": "missing"}), "p": project["project_id"]},
        )
    with c.store.read() as tx, pytest.raises(PVIError) as exc:
        c.ingest_tagging.protection.blocked(tx, c.assets.tag_snapshot(tx))
    assert exc.value.code == "PROTECTION_UNAVAILABLE"


def test_concurrent_tag_intent_has_one_winner(dual):
    from concurrent.futures import ThreadPoolExecutor

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual, "IMPORT_ONLY")
    drain(c)
    body = dict(
        expected_revision=view(dual, batch)["revision"],
        expected_source_context=api.get("/api/ingest/source-context").json(),
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(
                lambda key: s1.post(api, f"/api/ingest/batches/{batch['batch_id']}/tag", body, key),
                ["tab-one", "tab-two"],
            )
        )
    assert sorted(r.status_code for r in responses) == [202, 409]
    with c.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM ingest_tag_intents")).scalar() == 1
    run_worker(c, once=True)
    drain(c)
    assert view(dual, batch)["state"] == "SUCCEEDED"


def test_restore_cancelled_handoff_requires_explicit_retry_and_keeps_pool(dual, tmp_path):
    from fastapi.testclient import TestClient

    from pvi_core.bootstrap.container import build, maintenance
    from services.api.app import create_app

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    run_worker(c, once=True)
    current = view(dual, batch)
    with c.store.read() as tx:
        frozen_pool = c.scopes.handoff(tx, current["handoff_id"])["pool"]
    assert (
        s1.post(
            api,
            f"/api/ingest/batches/{batch['batch_id']}/cancel",
            {"expected_revision": current["revision"]},
            "cancel-before-backup",
        ).status_code
        == 200
    )
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "cancel-backup")
    maintenance().restore(tmp_path / "cancel-backup", tmp_path / "cancel-restore")
    restored = build(
        c.settings.model_copy(update={"data_dir": tmp_path / "cancel-restore"}),
        tagger_factory=c.tagging.factory,
    )
    try:
        run_worker(restored, once=True)
        with TestClient(create_app(restored, "test")) as client:
            client.headers["Authorization"] = "Bearer test"
            case = (restored, client)
            cancelled = view(case, batch)
            assert cancelled["tagging_state"] == "CANCELLED"
            response = s1.post(
                client,
                f"/api/ingest/batches/{batch['batch_id']}/retry",
                {"expected_revision": cancelled["revision"]},
                "restored-retry",
            )
            assert response.status_code == 202, response.text
            drain(restored)
            assert view(case, batch)["state"] == "SUCCEEDED"
            with restored.store.read() as tx:
                assert restored.scopes.handoff(tx, current["handoff_id"])["pool"] == frozen_pool
            maintenance().backup(restored.store, restored.settings.data_dir, tmp_path / "retried-backup")
    finally:
        restored.store.engine.dispose()


def test_import_options_source_labels_do_not_change_frozen_context(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    options = api.get("/api/ingest/options").json()
    assert options["source_context"] == api.get("/api/ingest/source-context").json()
    assert len(options["source_names"]) == 2
    assert all(isinstance(n, str) and n for n in options["source_names"].values())
    c.tags.enabled = False
    disabled = api.get("/api/ingest/options")
    assert disabled.status_code == 200
    assert disabled.json()["source_context"] is None
    assert disabled.json()["source_names"] == {}


@pytest.mark.parametrize(
    "attribute, reason",
    [("enabled", "CAPABILITY_DISABLED"), ("runtime_available", "PREDICTOR_UNAVAILABLE")],
)
def test_prediction_unavailable_batch_remains_readable_and_retry_action_matches_api(dual, attribute, reason):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    run_worker(c, once=True)
    setattr(c.tagging, attribute, False)
    drain(c)
    before = view(dual, batch)
    assert before["ingest_state"] == "SUCCEEDED"
    assert before["state"] == "PARTIAL"
    assert before["available_actions"]["retry"] == {"allowed": False, "reason_code": reason}
    route = f"/api/ingest/batches/{batch['batch_id']}/retry"
    blocked = s1.post(api, route, {"expected_revision": before["revision"]}, uid())
    assert blocked.status_code == 503, blocked.text
    assert blocked.json()["error"]["code"] == reason
    # Re-enable explicitly; durable original batch remains retryable without a new import.
    setattr(c.tagging, attribute, True)
    ready = view(dual, batch)
    assert ready["available_actions"]["retry"]["allowed"]
    assert s1.post(api, route, {"expected_revision": ready["revision"]}, uid()).status_code == 202
    drain(c)
    assert view(dual, batch)["state"] == "SUCCEEDED"

def test_reclaim_keeps_scoped_publication_receipt_in_backup(dual, tmp_path):
    from pvi_core.platform.adapters.maintenance import backup, restore

    c, api, _, _, sid, _ = dual
    predict(dual)
    activate(dual)
    sources = [m["source_id"] for m in api.get("/api/ingest/source-context").json()["members"]]
    batch, _, _ = intake(dual, review_sources=sources)
    drain(c)
    path = "/api/ingest/batches/" + batch["batch_id"]
    review = api.post(path + "/publish-preview", json={}).json()
    assert s1.post(api, path + "/publish", {"review": review["review"]}, uid()).status_code == 202
    drain(c)
    assert view(dual, batch)["publication_state"] == "CURRENT"
    with c.store.write() as tx:
        previous = c.tags.sources.pointer(tx)["projection_id"]
        owner = next(row for row in c.source_sets.pub.build_records(tx)
                     if row["projection_id"] == previous)
        queued = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
    drain(c)
    with c.store.write() as tx:
        assert c.jobs.get(tx, queued["job_id"])["state"] == "SUCCEEDED"
        r = c.source_sets.pub.retired_publications(tx, apply=True)
        assert r["retired_projections"] >= 1
        archive = c.source_sets.pub.build(tx, owner["build_id"])
        assert archive["state"] == "RETIRED"
        assert archive["input_json"] == owner["input_json"]
        assert archive["projection_id"] is None
    assert view(dual, batch)["publication_state"] == "CURRENT"
    package = tmp_path / "archive-backup"
    backup(c.store, c.settings.data_dir, package)
    assert json.loads((package / "manifest.json").read_text())["format_version"] == 9
    restore(package, tmp_path / "archive-restored")

def submit_scan_request(dual, key):
    c, api, *_ = dual
    with c.store.read() as tx:
        library = c.assets.libraries(tx)[0]
    context = api.get("/api/ingest/source-context").json()
    body = {
        "scopes": [{"library_id": library["library_id"], "expected_library_revision": library["revision"],
                    "selection": {"include": [{"kind": "DIRECTORY", "relative_path": "", "recursive": True}]}}],
        "expected_source_context": context | {"review_sources": [m["source_id"] for m in context["members"]]},
    }
    return s1.post(api, "/api/ingest/scan-requests", body, key), body


def test_scan_request_receipt_replay_and_worker_handoff(dual, monkeypatch, tmp_path):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    key = uid()
    original = c.ingest_tagging.preflight
    called = []
    def track(context, *, stopping=None):
        assert stopping is not None
        called.append(context)
        return original(context, stopping=stopping)
    monkeypatch.setattr(c.ingest_tagging, "preflight", track)
    response, body = submit_scan_request(dual, key)
    assert response.status_code == 202, response.text
    receipt = response.json()["requests"][0]
    assert not called and receipt["state"] == "QUEUED"
    assert s1.post(api, "/api/ingest/scan-requests", body, key).json() == response.json()
    assert api.get("/api/ingest/workstation/batches").json()["requests"][0]["job_id"] == receipt["job_id"]
    drain(c)
    assert len(called) == 1
    result = api.get("/api/ingest/workstation/batches").json()
    assert result["requests"] == []
    assert result["items"][0]["publication_state"] == "CURRENT"
    from pvi_core.platform.adapters.maintenance import backup, restore
    import sqlite3

    archive, restored = tmp_path/"scan-request-backup", tmp_path/"scan-request-restored"
    backup(c.store, c.settings.data_dir, archive)
    restore(archive, restored)
    with sqlite3.connect(restored/"db/pvi.sqlite3") as db:
        encoded = db.execute("SELECT payload_json FROM jobs WHERE job_id=?", (receipt["job_id"],)).fetchone()[0]
        batch = db.execute("SELECT accepted_batch_id FROM ingest_preparations WHERE preparation_id=?",
                           (receipt["preparation_id"],)).fetchone()[0]
    assert json.loads(encoded)["tag_context"] == body["expected_source_context"]
    assert batch == result["items"][0]["batch_id"]


def test_scan_request_failed_preflight_releases_library(dual, monkeypatch):
    from pvi_core.kernel.types import PVIError
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    original_preflight = c.ingest_tagging.preflight
    def fail(_, *, stopping=None):
        assert stopping is not None
        raise PVIError("MODEL_PROCESS_UNAVAILABLE", "模型预检失败", 503, reason_code="MODEL_CHECK_TIMEOUT")
    monkeypatch.setattr(c.ingest_tagging, "preflight", fail)
    response, body = submit_scan_request(dual, uid())
    assert response.status_code == 202
    drain(c)
    receipt = response.json()["requests"][0]
    prep = api.get("/api/ingest/preparations/"+receipt["preparation_id"]).json()
    assert prep["state"] == "FAILED" and prep["error"]["code"] == "MODEL_PROCESS_UNAVAILABLE"
    assert prep["error"]["reason_code"] == "MODEL_CHECK_TIMEOUT"
    result = api.get("/api/ingest/workstation/batches").json()
    assert result["requests"][0]["state"] == "FAILED" and not result["items"]
    retry = s1.post(api, "/api/ingest/scan-requests", body, uid())
    assert retry.status_code == 202
    second = retry.json()["requests"][0]
    assert [row["job_id"] for row in api.get("/api/ingest/workstation/batches").json()["requests"]] == [
        second["job_id"],
    ]
    drain(c)
    assert [row["job_id"] for row in api.get("/api/ingest/workstation/batches").json()["requests"]] == [
        second["job_id"],
    ]
    assert api.get("/api/jobs/"+receipt["job_id"]).json()["state"] == "FAILED"
    monkeypatch.setattr(c.ingest_tagging, "preflight", original_preflight)
    assert s1.post(api, "/api/ingest/scan-requests", body, uid()).status_code == 202
    drain(c)
    current = api.get("/api/ingest/workstation/batches").json()
    assert current["requests"] == []
    assert current["items"][0]["publication_state"] == "CURRENT"
    assert api.get("/api/jobs/"+second["job_id"]).json()["state"] == "FAILED"


def test_scan_request_rolls_back_all_scopes_on_conflict(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    response,body = submit_scan_request(dual, uid())
    assert response.status_code == 202
    with c.store.write() as tx:
        c.jobs.cancel(tx, response.json()["requests"][0]["job_id"])
    bad = body | {"scopes": body["scopes"]*2}
    assert s1.post(api, "/api/ingest/scan-requests", bad, uid()).status_code == 409
    assert len(api.get("/api/ingest/workstation/batches").json()["requests"]) == 1


def test_scan_request_cancel_during_preflight_and_restart_during_discovery(dual, monkeypatch):
    from threading import Event
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    response, body = submit_scan_request(dual, uid())
    receipt = response.json()["requests"][0]
    def cancel(_, *, stopping=None):
        assert stopping is not None
        with c.store.write() as tx:
            c.jobs.cancel(tx, receipt["job_id"])
    monkeypatch.setattr(c.ingest_tagging, "preflight", cancel)
    run_worker(c, once=True)
    assert api.get("/api/jobs/"+receipt["job_id"]).json()["state"] == "CANCELLED"
    assert not api.get("/api/ingest/workstation/batches").json()["items"]

    response = s1.post(api, "/api/ingest/scan-requests", body, uid())
    job = c.jobs.claim("previous-process")
    assert job["job_id"] == response.json()["requests"][0]["job_id"]
    stopping = Event()
    monkeypatch.setattr(c.ingest_tagging, "preflight", lambda _, *, stopping: stopping.set())
    c.ingest_tagging.run_scan_request(job, stopping)
    assert api.get("/api/jobs/"+job["job_id"]).json()["state"] == "RUNNING"
    c.store.begin_epoch()
    monkeypatch.undo()
    run_worker(c, once=True)
    drain(c)
    rows = api.get("/api/ingest/workstation/batches").json()["items"]
    assert len(rows) == 1 and rows[0]["publication_state"] == "CURRENT"
