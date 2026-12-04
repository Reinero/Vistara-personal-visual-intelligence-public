# ruff: noqa: F811
"""D2 tests use only isolated synthetic databases/images/weights."""

import json
import shutil
from pathlib import Path
from threading import Event

import pytest
from PIL import Image
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.config import Settings
from pvi_core.vision.tagging import file_hash
from services.worker.main import run_worker


def drain(c):
    for _ in range(30):
        with c.store.read() as tx:
            pending = [j for j in c.jobs.list(tx, limit=200)["items"] if j["state"] == "QUEUED"]
        if not pending:
            return
        run_worker(c, once=True)
    raise AssertionError("job loop did not drain")


@pytest.fixture
def dual(tagged, tmp_path):
    c, api, p, aid, source, path = tagged
    for i in range(3):
        Image.new("RGB", (20 + i, 25), ("red", "green", "yellow")[i]).save(source / f"other{i}.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    drain(c)
    other = tmp_path / "second-model"
    shutil.copytree(path.parent, other)
    data = json.loads((other / "manifest.json").read_text())
    data["tagger_id"] = "synthetic-second"
    weight = other / data["weights"]["path"]
    weight.write_bytes(b"second synthetic weights; not executable")
    data["weights"]["sha256"] = file_hash(weight)
    (other / "manifest.json").write_text(json.dumps(data))
    model = c.taggers.register(other / "manifest.json")
    q = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=model["fingerprint"],
            vocabulary_pack_version=p["vocabulary_version"],
            policy=p["policy"],
        ),
        status=201,
    )
    body = dict(
        format_version=1,
        aggregation_version=1,
        members=[dict(source_id=x["model_source_id"], profile_id=x["profile_id"]) for x in (p, q)],
        conflict_groups=[],
    )
    result = post(api, "/api/tags/source-sets", body, status=201)
    ids = [a["asset_id"] for a in api.get("/api/assets").json()["items"]]
    yield c, api, [p, q], ids, result["source_set_id"], body


def preview(case, sid=None):
    _, api, _, ids, default, *_ = case
    r = api.post(f"/api/tags/source-sets/{sid or default}/preview", json={"asset_ids": ids})
    assert r.status_code == 200, r.text
    return r.json()


def predict(case):
    c, api, _, _, sid, *_ = case
    selected = preview(case)
    group = post(
        api,
        f"/api/tags/source-sets/{sid}/prediction-runs",
        {"selection_id": selected["selection_id"]},
        status=202,
    )
    drain(c)
    result = api.get("/api/tags/source-set-prediction-runs/" + group["group_id"]).json()
    assert result["state"] == "SUCCEEDED", result
    return result


def activate(case, sid=None, partial=False, key=None):
    c, api, _, _, default, *_ = case
    sid = sid or default
    s = preview(case, sid)
    body = dict(
        selection_id=s["selection_id"],
        expected_activation_revision=s["activation_revision"],
        expected_projection_id=s["expected_projection_id"],
        confirm_partial=partial,
    )
    run = post(api, f"/api/tags/source-sets/{sid}/activate", body, key, status=202)
    drain(c)
    result = api.get("/api/tags/source-set-builds/" + run["build_id"]).json()
    assert result["state"] == "SUCCEEDED", result
    return result, body


def test_index_rebuild_resumes_after_service_shutdown(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        c.store.bump(tx, "taxonomy")
        queued = c.tag_projection.rebuild(tx, purpose="collection_tag_cleanup")
    job = c.jobs.claim("before-shutdown")
    assert job["job_id"] == queued["job_id"]
    stop = Event()
    stop.set()
    c.source_sets.run(job, stop)
    with c.store.read() as tx:
        assert c.jobs.get(tx, job["job_id"])["state"] == "QUEUED"
    assert not api.get("/api/tags/source-set-state").json()["valid"]
    drain(c)
    assert api.get("/api/tags/source-set-state").json()["valid"]
    with c.store.read() as tx:
        assert c.jobs.get(tx, job["job_id"])["state"] == "SUCCEEDED"


def test_dual_publication_complete_pairs_and_legacy_readers(dual):
    c, api, profiles, ids, sid, definition = dual
    initial = preview(dual)["coverage"]
    assert initial["total_pairs"] == 8 and initial["ready_pairs"] == 0
    s = preview(dual)
    post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=409,
    )
    group = predict(dual)
    assert len(group["members"]) == 2 and all(
        m["job"]["payload"]["payload_version"] == 2 for m in group["members"]
    )
    assert api.get("/api/tags/source-set-state").json()["active_source_set_id"] is None
    assert preview(dual)["coverage"]["ready_pairs"] == 8
    saved, body = activate(dual, key="publish-once")
    state = api.get("/api/tags/source-set-state").json()
    assert state["valid"] and state["active_source_set_id"] == sid and state["legacy_profile_id"] is None
    assert state["coverage"]["all_sources_ready"] == 4
    c.source_sets.secret = b"restarted"
    assert (
        post(api, f"/api/tags/source-sets/{sid}/activate", body, "publish-once", 202)["job_id"]
        == saved["job_id"]
    )
    assert (
        api.post(
            "/api/search/tags",
            json={"tag_query": "raw_tag:test_shape", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
        ).json()["error"]["code"]
        == "SOURCE_SET_UPGRADE_REQUIRED"
    )
    old = api.post("/api/search/tags", json={"tag_query": "NOT raw_tag:test_shape"})
    assert old.status_code == 200 and old.json()["count"] == 4
    meta = api.post(
        "/api/search/tags",
        json={"tag_query": "NOT user:hidden", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
    )
    assert meta.status_code == 200 and meta.json()["count"] == 4
    info = api.get("/api/tags/prediction-profiles").json()["items"]
    assert all(not p["active"] and p["active_in_source_set"] for p in info)
    with c.store.read() as tx:
        assert not c.retrieval_plans.repo.rows(tx, "consumptions")


def test_singleton_compatibility_and_deactivate_keep_confirmations(dual):
    c, api, profiles, ids, sid, _ = dual
    predict(dual)
    one = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            members=[dict(source_id=profiles[0]["model_source_id"], profile_id=profiles[0]["profile_id"])],
            conflict_groups=[],
        ),
        status=201,
    )["source_set_id"]
    activate(dual, one)
    r = api.post(
        "/api/search/tags",
        json={"tag_query": "raw_tag:test_shape", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
    )
    assert r.status_code == 200 and r.json()["count"] == 4
    concept = post(
        api,
        "/api/tags/concepts",
        dict(canonical_name="Confirmed", slug="confirmed", type="general", aliases=[]),
        status=201,
    )
    drain(c)
    post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=ids[0],
            target_key={"concept_id": concept["concept_id"]},
            action="ADD_CONFIRMED",
            expected_target_revision=0,
        ),
    )
    drain(c)
    activate(dual)
    r = api.post("/api/search/tags", json={"tag_query": "canonical:confirmed"})
    assert r.status_code == 200 and r.json()["count"] == 1
    p = api.post("/api/tags/source-sets/deactivate-preview", json={}).json()
    run = post(
        api,
        "/api/tags/source-sets/deactivate",
        dict(
            selection_id=p["selection_id"],
            expected_activation_revision=p["activation_revision"],
            expected_projection_id=p["expected_projection_id"],
            confirm=True,
        ),
        status=202,
    )
    drain(c)
    assert api.get("/api/jobs/" + run["job_id"]).json()["state"] == "SUCCEEDED"
    state = api.get("/api/tags/source-set-state").json()
    assert state["active_source_set_id"] is None and state["valid"]
    assert api.post("/api/search/tags", json={"tag_query": "canonical:confirmed"}).json()["count"] == 1


def test_revoked_active_source_can_be_excluded_and_all_can_deactivate(dual):
    c, api, ps, _, sid, _ = dual
    predict(dual)
    activate(dual)
    for p in ps:
        post(
            api,
            f"/api/tags/model-sources/{p['model_source_id']}/state",
            {"state": "REVOKED", "expected_revision": 1},
        )
    state = api.get("/api/tags/source-set-state")
    assert state.status_code == 200 and not state.json()["valid"]
    p = api.post("/api/tags/source-sets/deactivate-preview", json={})
    assert p.status_code == 200, p.text
    body = p.json()
    r = post(
        api,
        "/api/tags/source-sets/deactivate",
        dict(
            selection_id=body["selection_id"],
            expected_activation_revision=body["activation_revision"],
            expected_projection_id=body["expected_projection_id"],
            confirm=True,
        ),
        status=202,
    )
    drain(c)
    assert api.get("/api/jobs/" + r["job_id"]).json()["state"] == "SUCCEEDED"
    assert api.get("/api/tags/source-set-state").json()["valid"]


def test_partial_coverage_is_explicit_and_corrupt_cache_never_counts_as_missing(dual):
    c, api, ps, ids, sid, _ = dual
    from test_auto_tags import queue

    case = (c, api, ps[0], ids[0])
    queue(case)
    drain(c)
    coverage = preview(dual)["coverage"]
    assert (
        coverage["total_pairs"] == 8 and coverage["ready_pairs"] == 1 and coverage["all_sources_ready"] == 0
    )
    activate(dual, partial=True)
    with c.store.read() as tx:
        assert c.tag_governance.projection(tx)["data"]["publication_coverage"] == coverage
        row = c.taggers.predictions_for(tx, ps[0]["fingerprint"])[0]
    (c.settings.data_dir / row["output_ref"]).write_text("{}")
    assert api.post(f"/api/tags/source-sets/{sid}/preview", json={"asset_ids": ids}).status_code == 409


def test_same_weight_alias_cannot_be_counted_twice(dual):
    c, api, ps, _, _, _ = dual
    # A second profile of the same source is not a second independent judgment.
    q = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=ps[0]["fingerprint"],
            vocabulary_pack_version=ps[0]["vocabulary_version"],
            policy=ps[0]["policy"],
        ),
        status=201,
    )
    post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            members=[dict(source_id=x["model_source_id"], profile_id=x["profile_id"]) for x in (ps[0], q)],
            conflict_groups=[],
        ),
        status=422,
    )


def test_two_builds_cannot_overwrite_a_new_pointer(dual):
    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    body = dict(
        selection_id=s["selection_id"],
        expected_activation_revision=s["activation_revision"],
        expected_projection_id=s["expected_projection_id"],
    )
    a = post(api, f"/api/tags/source-sets/{sid}/activate", body, status=202)
    b = post(api, f"/api/tags/source-sets/{sid}/activate", body, status=202)
    drain(c)
    ra = api.get("/api/tags/source-set-builds/" + a["build_id"]).json()
    rb = api.get("/api/tags/source-set-builds/" + b["build_id"]).json()
    assert {ra["state"], rb["state"]} == {"SUCCEEDED", "SUPERSEDED"}
    state = api.get("/api/tags/source-set-state").json()
    assert state["activation_revision"] == 1


def test_explicit_rebuild_replays_without_refreezing(dual, monkeypatch):
    c, api, _, _, _, _ = dual
    predict(dual)
    activate(dual)
    headers = {"Idempotency-Key": "repeat-source-rebuild-receipt"}
    path = "/api/tags/projections/rebuild"
    first = api.post(path, json={}, headers=headers)
    assert first.status_code == 202, first.text

    def reject_duplicate_prepare():
        raise AssertionError("a recorded request must not freeze the source input again")

    monkeypatch.setattr(c.source_sets, "prepare_rebuild", reject_duplicate_prepare)
    repeat = api.post(path, json={}, headers=headers)
    assert repeat.status_code == 202 and repeat.json() == first.json()
    drain(c)
    assert api.get("/api/jobs/" + first.json()["job_id"]).json()["state"] == "SUCCEEDED"


@pytest.mark.parametrize("failure", ["disk", "commit_memory"])
def test_resource_failure_preserves_old_pointer_and_retry_reuses_complete_chunks(dual, monkeypatch, failure):
    import errno

    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    before = api.get("/api/tags/source-set-state").json()
    submit = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(
            selection_id=s["selection_id"],
            expected_activation_revision=s["activation_revision"],
            expected_projection_id=s["expected_projection_id"],
        ),
        status=202,
    )
    def full(*args):
        raise OSError(errno.ENOSPC, "synthetic disk full")

    def consume_commit_memory(_tx, _frozen, _data, verified, _guard):
        patch.setattr("pvi_core.workflows.source_sets.commit_headroom", lambda: 0)
        return verified

    with monkeypatch.context() as patch:
        if failure == "disk":
            patch.setattr(c.source_sets.pub, "commit", full)
            code = "DISK_FULL"
        else:
            patch.setattr(c.source_sets, "_stage_search_postings", consume_commit_memory)
            code = "SOURCE_PUBLICATION_CAPACITY_EXCEEDED"
        drain(c)
    assert api.get("/api/jobs/" + submit["job_id"]).json()["error"]["code"] == code
    assert api.get("/api/tags/source-set-state").json() == before
    with c.store.read() as tx:
        chunks = json.loads(c.source_sets.pub.build(tx, submit["build_id"])["chunks_json"])
        assert sum(len(c.source_sets.pub.chunk(tx, cid)["rows"]) for cid in chunks) == 4
    retried = post(api, "/api/jobs/" + submit["job_id"] + "/retry", {}, status=202)
    drain(c)
    assert api.get("/api/jobs/" + retried["job_id"]).json()["state"] == "SUCCEEDED"
    with c.store.read() as tx:
        assert json.loads(c.source_sets.pub.build(tx, submit["build_id"])["chunks_json"]) == chunks


def test_backup_restore_and_gc_preserve_published_chunks(dual, tmp_path):
    c, api, _, _, sid, _ = dual
    predict(dual)
    activate(dual)
    before = post(api, "/api/tags/source-set-chunks/gc", {"apply": True})
    assert before["deleted"] == 0
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(Settings(data_dir=tmp_path / "restored", modules={"taxonomy": True}))
    with restored.store.read() as tx:
        d = restored.tag_governance.projection(tx)["data"]
        assert len(d["assets"]) == 4 and d["multi_source"]
    restored.store.engine.dispose()


def test_alias_family_with_identical_weights_is_rejected(dual, tmp_path):
    c, api, ps, *_ = dual
    with c.store.read() as tx:
        m = c.taggers.manifest(tx, ps[0]["fingerprint"])
    m = {k: v for k, v in m.items() if k != "label_data"}
    m["tagger_id"] = "same-weight-alias"
    m["revision"] = "a"
    path = tmp_path / "alias.json"
    path.write_text(json.dumps(m))
    reg = c.taggers.register(path)
    p = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=reg["fingerprint"],
            vocabulary_pack_version=ps[0]["vocabulary_version"],
            policy=ps[0]["policy"],
        ),
        status=201,
    )
    result = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            members=[dict(source_id=x["model_source_id"], profile_id=x["profile_id"]) for x in (ps[0], p)],
            conflict_groups=[],
        ),
        status=422,
    )
    assert result["error"]["code"] == "DUPLICATE_MODEL_SOURCE"


def test_one_failed_source_retries_only_failed_jobs_and_keeps_old_group(dual):
    c, api, ps, _, sid, _ = dual
    original = c.tagging.factory
    calls = {}

    def failing(m):
        calls[m["tagger_id"]] = calls.get(m["tagger_id"], 0) + 1
        if m["tagger_id"] == "synthetic-second":
            raise RuntimeError("synthetic unavailable predictor")
        return original(m)

    c.tagging.factory = failing
    s = preview(dual)
    old = post(
        api, f"/api/tags/source-sets/{sid}/prediction-runs", {"selection_id": s["selection_id"]}, status=202
    )
    drain(c)
    history = api.get("/api/tags/source-set-prediction-runs/" + old["group_id"]).json()
    assert history["state"] == "PARTIAL"
    successful = next(m for m in history["members"] if m["job"]["state"] == "SUCCEEDED")
    c.tagging.factory = original
    new = post(api, f"/api/tags/source-set-prediction-runs/{old['group_id']}/retry", {}, status=202)
    drain(c)
    assert api.get("/api/tags/source-set-prediction-runs/" + new["group_id"]).json()["state"] == "SUCCEEDED"
    assert api.get("/api/tags/source-set-prediction-runs/" + old["group_id"]).json()["state"] == "PARTIAL"
    assert (
        next(m for m in new["members"] if m["source_id"] == successful["source_id"])["job_id"]
        == successful["job_id"]
    )


def test_cancelled_group_keeps_fixed_scope_on_retry(dual):
    c, api, _, _, sid, _ = dual
    s = preview(dual)
    old = post(
        api, f"/api/tags/source-sets/{sid}/prediction-runs", {"selection_id": s["selection_id"]}, status=202
    )
    result = post(api, f"/api/tags/source-set-prediction-runs/{old['group_id']}/cancel", {})
    assert result["state"] == "CANCELLED"
    again = post(api, f"/api/tags/source-set-prediction-runs/{old['group_id']}/retry", {}, status=202)
    drain(c)
    assert api.get("/api/tags/source-set-prediction-runs/" + again["group_id"]).json()["state"] == "SUCCEEDED"
    assert api.get("/api/tags/source-set-state").json()["active_source_set_id"] is None


def test_active_group_publishes_aggregate_but_old_generation_only_caches(dual):
    c, api, _, _, sid, _ = dual
    activate(dual, partial=True)
    s = preview(dual)
    group = post(
        api, f"/api/tags/source-sets/{sid}/prediction-runs", {"selection_id": s["selection_id"]}, status=202
    )
    drain(c)
    state = api.get("/api/tags/source-set-state").json()
    assert state["coverage"]["ready_pairs"] == 8
    assert api.get("/api/tags/source-set-prediction-runs/" + group["group_id"]).json()["state"] == "SUCCEEDED"
    # A new generation is explicit; prior group records keep the prior generation.
    activate(dual)
    with c.store.read() as tx:
        old = next(m for m in group["members"])
        job = c.jobs.get(tx, old["job_id"])
    before = api.get("/api/tags/source-set-state").json()["projection_id"]
    assert c.source_sets.incremental(job, old["profile_id"], Event()) is False
    assert api.get("/api/tags/source-set-state").json()["projection_id"] == before


def test_revocation_pauses_automatic_processing_and_restore_does_not_reenable(dual):
    c, api, ps, _, sid, _ = dual
    predict(dual)
    activate(dual)
    settings = api.get("/api/tags/prediction-settings").json()
    post(
        api,
        "/api/tags/prediction-settings",
        dict(
            expected_revision=settings["revision"],
            expected_active_profile_id=None,
            expected_active_source_set_id=sid,
            auto_process_new=True,
            library_scope={"mode": "ALL_ENABLED", "ids": []},
        ),
    )
    source = ps[0]["model_source_id"]
    post(api, f"/api/tags/model-sources/{source}/state", dict(expected_revision=1, state="REVOKED"))
    paused = api.get("/api/tags/prediction-settings")
    assert paused.status_code == 200 and not paused.json()["auto_process_new"]
    post(api, f"/api/tags/model-sources/{source}/state", dict(expected_revision=2, state="AVAILABLE"))
    settings = api.get("/api/tags/prediction-settings").json()
    assert not settings["auto_process_new"]
    post(
        api,
        "/api/tags/prediction-settings",
        dict(
            expected_revision=settings["revision"],
            expected_active_profile_id=None,
            expected_active_source_set_id=sid,
            auto_process_new=True,
            library_scope={"mode": "ALL_ENABLED", "ids": []},
        ),
        status=503,
    )


def test_stale_catalog_preview_and_archive_in_use(dual):
    c, api, ps, _, sid, _ = dual
    s = preview(dual)
    with c.store.write() as tx:
        c.store.bump(tx)
    result = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(
            selection_id=s["selection_id"],
            expected_activation_revision=s["activation_revision"],
            expected_projection_id=s["expected_projection_id"],
            confirm_partial=True,
        ),
        status=409,
    )
    assert result["error"]["code"] == "SELECTION_STALE"
    predict(dual)
    activate(dual)
    result = post(
        api,
        f"/api/tags/model-sources/{ps[0]['model_source_id']}/state",
        dict(expected_revision=1, state="ARCHIVED"),
        status=409,
    )
    assert result["error"]["code"] == "SOURCE_IN_USE"


def test_activation_rechecks_assignment_changes_without_revision_bump(dual, monkeypatch):
    c, api, profiles, ids, sid, _ = dual
    predict(dual)
    selected = preview(dual)
    prepare = c.source_sets.prepare_activation

    def prepare_then_change(*args):
        prepared = prepare(*args)
        with c.store.write() as tx:
            before = c.store.revision(tx, "prediction")
            c.tags.assignment(tx, profiles[0]["profile_id"], ids[0], "FAILED", "TEST_FAILURE")
            assert c.store.revision(tx, "prediction") == before
        return prepared

    monkeypatch.setattr(c.source_sets, "prepare_activation", prepare_then_change)
    rejected = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        {
            "selection_id": selected["selection_id"],
            "expected_activation_revision": selected["activation_revision"],
            "expected_projection_id": selected["expected_projection_id"],
        },
        status=409,
    )
    assert rejected["error"]["code"] == "SELECTION_STALE"


def test_atomic_commit_failure_does_not_leave_pointer_or_success_receipt(dual, monkeypatch):
    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=202,
    )
    original = c.jobs.finish

    def fail(tx, jid, token, state, error=None):
        if state == "SUCCEEDED":
            raise RuntimeError("synthetic interruption before transaction commit")
        return original(tx, jid, token, state, error)

    monkeypatch.setattr(c.jobs, "finish", fail)
    drain(c)
    assert api.get("/api/tags/source-set-state").json()["active_source_set_id"] is None
    with c.store.read() as tx:
        assert c.source_sets.pub.build(tx, run["build_id"])["projection_id"] is None
        assert c.jobs.get(tx, run["job_id"])["state"] == "FAILED"
    monkeypatch.setattr(c.jobs, "finish", original)
    again = post(api, "/api/jobs/" + run["job_id"] + "/retry", {}, status=202)
    drain(c)
    assert api.get("/api/jobs/" + again["job_id"]).json()["state"] == "SUCCEEDED"


@pytest.mark.parametrize("target", ["chunk", "directory"])
def test_corrupt_chunk_prevents_read_and_backup(dual, tmp_path, target):
    from pvi_core.kernel.tag_types import canonical, checksum
    from pvi_core.kernel.types import PVIError

    c, api, _, _, sid, _ = dual
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        if target == "chunk":
            row = c.tags.repo.rows(tx, "tag_source_chunks")[0]
            c.tags.repo.update(tx, "tag_source_chunks", {"chunk_id": row["chunk_id"]}, {"data_json": "{}"})
        else:
            pid = c.tags.sources.pointer(tx)["projection_id"]
            row = c.source_sets.pub.projection_record(tx, pid)
            data = json.loads(row["data_json"])
            data["chunk_ends"][0] = "invalid-upper-bound"
            c.tags.repo.update(
                tx, "tag_projections", {"projection_id": pid},
                {"data_json": canonical(data), "checksum": checksum(data)},
            )
    state = api.get("/api/tags/source-set-state").json()
    assert not state["valid"] and state["reason_code"] == "TAG_ARTIFACT_INVALID"
    with pytest.raises(PVIError) as exc:
        maintenance().backup(c.store, c.settings.data_dir, tmp_path / "bad-backup")
    assert exc.value.code == "BACKUP_CORRUPT"


def test_process_crash_after_chunks_recovers_under_new_lease(dual):
    import subprocess
    import sys
    import time

    from sqlalchemy import text

    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=202,
    )
    code = """
import os,sys
from pathlib import Path
from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.worker.main import run_worker
c=build(Settings(data_dir=Path(sys.argv[1]),modules={'taxonomy':True}))
original=c.jobs.finish
def crash(tx,jid,token,state,error=None):
 if state=='SUCCEEDED':os._exit(29)
 return original(tx,jid,token,state,error)
c.jobs.finish=crash
run_worker(c,once=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(c.settings.data_dir)],
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 29
    with c.store.write() as tx:
        row = c.source_sets.pub.build(tx, run["build_id"])
        chunk_ids = json.loads(row["chunks_json"])
        assert len(chunk_ids) == 1
        assert c.tags.sources.pointer(tx)["source_set_id"] is None
        tx.connection.execute(
            text("UPDATE jobs SET lease_until=:t WHERE job_id=:j"), {"t": time.time() - 1, "j": run["job_id"]}
        )
    run_worker(c, once=True)
    assert api.get("/api/jobs/" + run["job_id"]).json()["state"] == "SUCCEEDED"
    with c.store.read() as tx:
        assert json.loads(c.source_sets.pub.build(tx, run["build_id"])["chunks_json"]) == chunk_ids


def test_cancellation_at_last_checkpoint_never_publishes(dual, monkeypatch):
    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=202,
    )
    original = c.source_sets.compute

    def cancel(job, *args):
        result = original(job, *args)
        with c.store.write() as tx:
            c.jobs.cancel(tx, job["job_id"])
        return result

    monkeypatch.setattr(c.source_sets, "compute", cancel)
    drain(c)
    assert api.get("/api/jobs/" + run["job_id"]).json()["state"] == "CANCELLED"
    assert api.get("/api/tags/source-set-state").json()["active_source_set_id"] is None


def test_fact_change_after_preview_supersedes_frozen_build(dual):
    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=202,
    )
    post(
        api,
        "/api/tags/concepts",
        dict(canonical_name="new fact", slug="new_fact", type="general", aliases=[]),
        status=201,
    )
    drain(c)
    assert api.get("/api/tags/source-set-builds/" + run["build_id"]).json()["state"] == "SUPERSEDED"
    assert api.get("/api/tags/source-set-state").json()["active_source_set_id"] is None


def test_gc_retains_superseded_checkpoint_references_for_backup(dual, tmp_path, monkeypatch):
    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=202,
    )

    def fail(*args):
        raise RuntimeError("synthetic stop before commit")

    monkeypatch.setattr(c.source_sets.pub, "commit", fail)
    drain(c)
    with c.store.write() as tx:
        row = c.source_sets.pub.build(tx, run["build_id"])
        chunks = json.loads(row["chunks_json"])
        assert chunks
        c.source_sets.pub.update_build(tx, run["build_id"], {"state": "SUPERSEDED"})
    result = post(api, "/api/tags/source-set-chunks/gc", {"apply": True})
    assert not set(chunks) & set(result["candidate_ids"])
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "retained")


def test_automatic_reconcile_is_per_source_and_never_retries_failed_source(dual):
    from test_auto_tags import queue

    from scripts.synthetic_tagger import SyntheticTagger

    c, api, ps, ids, sid, _ = dual
    predict(dual)
    activate(dual)
    settings = api.get("/api/tags/prediction-settings").json()
    post(
        api,
        "/api/tags/prediction-settings",
        dict(
            expected_revision=settings["revision"],
            expected_active_profile_id=None,
            expected_active_source_set_id=sid,
            auto_process_new=True,
            library_scope={"mode": "ALL_ENABLED", "ids": []},
        ),
    )
    c.tagging.enabled = False
    with c.store.read() as tx:
        library = c.assets.libraries(tx)[0]
    Image.new("RGB", (17, 19), "purple").save(Path(library["root"]) / "new.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, library["library_id"], True)
    drain(c)
    new = next(a["asset_id"] for a in api.get("/api/assets").json()["items"] if a["asset_id"] not in ids)
    c.tagging.enabled = True

    def factory(m):
        if m["tagger_id"] == "synthetic-second":
            raise RuntimeError("synthetic unavailable source")
        return SyntheticTagger(m)

    c.tagging.factory = factory
    queue((c, api, ps[1], new))
    drain(c)
    with c.store.read() as tx:
        runs = [
            r
            for r in c.taggers.run_records(tx)
            if new in {a["asset_id"] for a in json.loads(r["manifest_json"])["assets"]}
        ]
        assert len(runs) == 2
        states = {r["profile_id"]: c.jobs.get(tx, r["job_id"])["state"] for r in runs}
        assert states == {ps[0]["profile_id"]: "SUCCEEDED", ps[1]["profile_id"]: "FAILED"}
    c.source_sets.reconcile()
    with c.store.read() as tx:
        assert len(c.taggers.run_records(tx)) == 4
    assert api.get("/api/tags/source-set-state").json()["coverage"]["ready_pairs"] == 9


def test_legacy_candidates_and_album_never_silently_use_only_confirmed(dual):
    c, api, ps, ids, sid, _ = dual
    predict(dual)
    one = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            members=[dict(source_id=ps[0]["model_source_id"], profile_id=ps[0]["profile_id"])],
            conflict_groups=[],
        ),
        status=201,
    )["source_set_id"]
    activate(dual, one)
    c.collections.enabled = True
    definition = dict(
        version=1,
        name="legacy",
        query_schema_version=2,
        label_scope="EFFECTIVE",
        filter_expression={
            "ast_version": 1,
            "tag_source": None,
            "root": {"kind": "predicate", "field": "raw_tag", "value": "test_shape"},
        },
        library_scope={"mode": "ALL_ENABLED", "ids": []},
        include_hidden=False,
        sort="imported_desc",
    )
    p = api.post("/api/albums/preview", json={"definition": definition})
    assert p.status_code == 200, p.text
    album = post(
        api,
        "/api/albums",
        {"definition": p.json()["definition"], "preview_token": p.json()["preview_token"]},
        status=201,
    )
    activate(dual)
    r = api.post(
        "/api/query/suggestions",
        json={"field": "raw_tag", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "SOURCE_SET_UPGRADE_REQUIRED"
    metadata = api.get("/api/albums/" + album["album_id"]).json()
    assert not metadata["execution_available"] and metadata["compatibility_state"] == "NEEDS_SCOPE_UPGRADE"
    renamed = post(
        api,
        "/api/albums/" + album["album_id"] + "/update",
        {"expected_revision": album["revision"], "name": "still readable"},
    )
    assert renamed["definition"]["name"] == "still readable"
    assert api.get("/api/albums/" + album["album_id"] + "/items").status_code == 409


def test_conflict_preview_and_singleton_legacy_unknown_semantics(dual):
    c, api, ps, ids, sid, _ = dual
    predict(dual)
    a = post(
        api,
        "/api/tags/concepts",
        dict(canonical_name="Choice A", slug="choice_a", type="general", aliases=[]),
        status=201,
    )
    b = post(
        api,
        "/api/tags/concepts",
        dict(canonical_name="Choice B", slug="choice_b", type="general", aliases=[]),
        status=201,
    )
    with c.store.read() as tx:
        model = c.taggers.manifest(tx, ps[0]["fingerprint"])
    post(
        api,
        "/api/tags/vocabularies",
        dict(
            version="conflict-v1",
            namespace="synthetic",
            label_manifest_hash=model["labels"]["sha256"],
            mappings={"0": a["concept_id"], "1": b["concept_id"]},
        ),
        status=201,
    )
    p = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=ps[0]["fingerprint"],
            vocabulary_pack_version="conflict-v1",
            policy=dict(
                thresholds={"general": 0.1}, enabled_categories=["general"], mutual_exclusions=[], margin=0
            ),
        ),
        status=201,
    )
    one = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            members=[dict(source_id=p["model_source_id"], profile_id=p["profile_id"])],
            conflict_groups=[[a["concept_id"], b["concept_id"]]],
        ),
        status=201,
    )["source_set_id"]
    assert preview(dual, one)["coverage"]["conflict_count"] == 4
    activate(dual, one)
    result = api.post(
        "/api/search/tags",
        json={"tag_query": "NOT canonical:choice_a", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
    ).json()
    assert result["count"] == 0 and result["unknown_count"] == 4
    post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=ids[0],
            target_key={"concept_id": a["concept_id"]},
            action="SUPPRESS_PREDICTION",
            expected_target_revision=0,
        ),
    )
    drain(c)
    result = api.post(
        "/api/search/tags",
        json={"tag_query": "canonical:choice_b", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
    ).json()
    assert result["count"] == 1 and result["unknown_count"] == 3


@pytest.mark.parametrize("confirm", [False, 1, "true"])
def test_deactivation_requires_explicit_boolean_confirmation(dual, confirm):
    _, api, *_ = dual
    response = api.post(
        "/api/tags/source-sets/deactivate",
        headers={"Idempotency-Key": "invalid-confirm"},
        json=dict(
            selection_id="not-used",
            expected_activation_revision=0,
            expected_projection_id=None,
            confirm=confirm,
        ),
    )
    assert response.status_code == 422


@pytest.mark.parametrize("paged", [False, True])
def test_multiple_chunks_resume_only_complete_prefix(dual, monkeypatch, tmp_path, paged):
    import errno

    from pvi_core.kernel import source_publication_input

    if paged:
        monkeypatch.setattr(source_publication_input, "PAGE_ROWS", 32)
    c, api, ps, _, sid, definition = dual
    with c.store.read() as tx:
        library = c.assets.libraries(tx)[0]
    for i in range(101):
        Image.new("RGB", (10, 10), (i, (i * 3) % 256, 17)).save(Path(library["root"]) / f"chunk-{i}.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, library["library_id"], True)
    drain(c)
    ids = api.get("/api/assets?limit=200").json()["items"]
    assert len(ids) == 105
    expanded = (c, api, ps, [a["asset_id"] for a in ids], sid, definition)
    predict(expanded)
    s = preview(expanded)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=202,
    )
    original = c.source_sets.pub.save_chunk

    writes = []

    def fail_second(tx, data):
        writes.append(data)
        if len(writes) == 2:
            raise OSError(errno.ENOSPC, "synthetic second chunk failure")
        return original(tx, data)

    monkeypatch.setattr(c.source_sets.pub, "save_chunk", fail_second)
    drain(c)
    with c.store.read() as tx:
        stored = c.source_sets.pub.build(tx, run["build_id"])
        prefix = json.loads(stored["chunks_json"])
        assert (source_publication_input.MARKER in json.loads(stored["input_json"])) == paged
        expected_input = c.source_sets.pub.frozen_input(tx, stored)
        assert len(prefix) == 1 and c.tags.sources.pointer(tx)["source_set_id"] is None
    if paged:
        maintenance().backup(c.store, c.settings.data_dir, tmp_path / "paged-backup")
        copied_settings = c.settings.model_copy(update={"data_dir": tmp_path / "paged-copy"})
        maintenance().restore(tmp_path / "paged-backup", copied_settings.data_dir)
        copied = build(copied_settings)
        try:
            with copied.store.write() as tx:
                row = copied.source_sets.pub.build(tx, run["build_id"])
                assert copied.source_sets.pub.frozen_input(tx, row) == expected_input
                retry = copied.source_sets.retry(tx, copied.jobs.get(tx, run["job_id"]))
            drain(copied)
            with copied.store.read() as tx:
                assert copied.jobs.get(tx, retry["job_id"])["state"] == "SUCCEEDED"
                restored_chunks = json.loads(copied.source_sets.pub.build(tx, run["build_id"])["chunks_json"])
                assert len(restored_chunks) > 1 and restored_chunks[:1] == prefix
                assert sum(len(copied.source_sets.pub.chunk(tx, cid)["rows"]) for cid in restored_chunks) == 105
                assert copied.tags.sources.pointer(tx)["source_set_id"] == sid
                assert len(copied.tag_governance.projection(tx)["data"]["assets"]) == 105
        finally:
            copied.store.engine.dispose()
        return
    monkeypatch.setattr(c.source_sets.pub, "save_chunk", original)
    retry = post(api, "/api/jobs/" + run["job_id"] + "/retry", {}, status=202)
    drain(c)
    assert api.get("/api/jobs/" + retry["job_id"]).json()["state"] == "SUCCEEDED"
    with c.store.read() as tx:
        chunks = json.loads(c.source_sets.pub.build(tx, run["build_id"])["chunks_json"])
        assert len(chunks) > 1 and chunks[:1] == prefix
        assert sum(len(c.source_sets.pub.chunk(tx, cid)["rows"]) for cid in chunks) == 105
        assert len(c.tag_governance.projection(tx)["data"]["assets"]) == 105


def test_chunk_mutation_after_verification_rejects_publication(dual, monkeypatch):
    from sqlalchemy import text

    c, api, _, _, sid, _ = dual
    predict(dual)
    with c.store.write() as tx:
        run = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid, activate=True))
    verify = c.source_sets.pub.verify_chunks
    modified = {}

    def change_chunk(tx, frozen, data, guard, bid):
        result = verify(tx, frozen, data, guard, bid)
        modified["id"] = result.ids[0]
        with c.store.write() as writer:
            modified["data"] = writer.connection.execute(
                text("SELECT data_json FROM tag_source_chunks WHERE chunk_id=:id"), modified,
            ).scalar_one()
            writer.connection.execute(
                text("UPDATE tag_source_chunks SET data_json='{}' WHERE chunk_id=:id"), modified,
            )
        return result

    monkeypatch.setattr(c.source_sets.pub, "verify_chunks", change_chunk)
    drain(c)
    job = api.get("/api/jobs/" + run["job_id"]).json()
    assert job["state"] == "FAILED" and job["error"]["code"] == "SOURCE_CONTEXT_CHANGED"
    with c.store.write() as tx:
        assert c.tags.sources.pointer(tx)["source_set_id"] is None
        tx.connection.execute(
            text("UPDATE tag_source_chunks SET data_json=:data WHERE chunk_id=:id"), modified,
        )
    monkeypatch.setattr(c.source_sets.pub, "verify_chunks", verify)
    retry = post(api, "/api/jobs/" + job["job_id"] + "/retry", {}, status=202)
    drain(c)
    with c.store.read() as tx:
        assert c.jobs.get(tx, retry["job_id"])["state"] == "SUCCEEDED"
        assert c.tags.sources.pointer(tx)["source_set_id"] == sid


def test_input_page_mutation_after_verify_preserves_active_pointer(dual, monkeypatch):
    from sqlalchemy import text

    from pvi_core.kernel import source_publication_input

    monkeypatch.setattr(source_publication_input, "PAGE_ROWS", 2)
    c, api, _, _, sid, _ = dual
    predict(dual)
    with c.store.write() as tx:
        run = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid, activate=True))
    verify = c.source_sets.pub.verify_chunks

    def change_input(tx, frozen, data, guard, bid):
        result = verify(tx, frozen, data, guard, bid)
        with c.store.write() as writer:
            changed = writer.connection.execute(
                text("UPDATE tag_source_input_pages SET data_json='[]' WHERE build_id=:bid AND ordinal=0"),
                {"bid": bid},
            )
            assert changed.rowcount == 1
        return result

    monkeypatch.setattr(c.source_sets.pub, "verify_chunks", change_input)
    drain(c)
    job = api.get("/api/jobs/" + run["job_id"]).json()
    assert job["state"] == "FAILED" and job["error"]["code"] == "SOURCE_CONTEXT_CHANGED"
    with c.store.read() as tx:
        assert c.tags.sources.pointer(tx)["projection_id"] is None


def test_mutated_source_assignment_rejects_prepared_activation(dual):
    from sqlalchemy import text

    from pvi_core.kernel.types import PVIError

    c, _, profiles, _, sid, _ = dual
    predict(dual)
    selection = preview(dual)
    prepared = c.source_sets.prepare_activation(sid, {
        "selection_id": selection["selection_id"],
        "expected_activation_revision": selection["activation_revision"],
        "expected_projection_id": selection["expected_projection_id"],
    })
    with c.store.write() as tx:
        tx.connection.execute(text("UPDATE tag_prediction_assignments SET state='STALE' WHERE profile_id=:id"),
                              {"id": profiles[0]["profile_id"]})
    with c.store.write() as tx, pytest.raises(PVIError) as exc:
        c.source_sets.accept_activation(tx, prepared)
    assert exc.value.code == "SELECTION_STALE"


@pytest.mark.parametrize("spill_on_size", [False, True])
def test_external_source_input_is_sealed_and_restored(dual, monkeypatch, tmp_path, spill_on_size):
    from sqlalchemy import text

    from pvi_core.kernel import source_publication_input
    from pvi_core.kernel.types import PVIError

    c, _, _, ids, sid, _ = dual
    monkeypatch.setattr(source_publication_input, "PAGE_ROWS", 2)
    if spill_on_size:
        monkeypatch.setattr("pvi_core.taxonomy.source_input_artifact.MAX_INLINE_BYTES", 100)
    else:
        monkeypatch.setattr("pvi_core.taxonomy.source_input_artifact.MIN_ARTIFACT_ASSETS", 1)
    predict(dual)
    activate(dual)
    with c.store.read() as tx:
        (bid, artifact) = tx.connection.execute(text("SELECT build_id,input_artifact FROM tag_source_builds")).one()
        assert not list(c.source_sets.pub.repo.source_input_pages(tx, bid))
        frozen = c.source_sets.pub.frozen_input(tx, c.source_sets.pub.build(tx, bid))
        assert frozen["source_set_id"] == sid and {item["asset_id"] for item in frozen["assets"]} == set(ids)
    ref, digest = json.loads(artifact)
    backup = tmp_path / "external-input-backup"
    service = maintenance()
    service.backup(c.store, c.settings.data_dir, backup)
    assert json.loads((backup / "manifest.json").read_bytes())["files"][ref] == digest
    settings = c.settings.model_copy(update={"data_dir": tmp_path / "external-input-restored"})
    service.restore(backup, settings.data_dir)
    reopened = build(settings)
    try:
        with reopened.store.read() as tx:
            assert reopened.source_sets.pub.frozen_input(tx, reopened.source_sets.pub.build(tx, bid)) == frozen
    finally:
        reopened.store.engine.dispose()
    with (backup / ref).open("ab") as stream:
        stream.write(b"not a source page")
    with pytest.raises(PVIError) as error:
        service.restore(backup, tmp_path / "external-input-corrupt")
    assert error.value.code == "BACKUP_CORRUPT"


def test_missing_input_page_rejects_backup(dual, monkeypatch, tmp_path):
    from sqlalchemy import text

    from pvi_core.kernel import source_publication_input
    from pvi_core.kernel.types import PVIError

    monkeypatch.setattr(source_publication_input, "PAGE_ROWS", 4)
    c, _, _, _, sid, _ = dual
    predict(dual)
    with c.store.write() as tx:
        run = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
        row = c.source_sets.pub.build(tx, run["build_id"])
        assert source_publication_input.MARKER in json.loads(row["input_json"])
        tx.connection.execute(
            text("DELETE FROM tag_source_input_pages WHERE build_id=:bid AND ordinal=0"),
            {"bid": run["build_id"]},
        )
    with pytest.raises(PVIError) as error:
        maintenance().backup(c.store, c.settings.data_dir, tmp_path / "bad-paged-backup")
    assert error.value.code == "BACKUP_CORRUPT"


@pytest.mark.parametrize("old_format,old_schema", [
    (9, "0034_source_input_artifact"),
    (10, "0035_source_input_page_codec"),
])
def test_source_page_upgrade_keeps_old_backup_and_guards_shared_backup(dual, monkeypatch, tmp_path, old_format, old_schema):
    from sqlalchemy import text

    from pvi_core.kernel import source_publication_input
    from pvi_core.kernel.types import PVIError
    from pvi_core.platform.adapters.source_storage import reclaim_reusable_pages
    from pvi_core.taxonomy.adapters.source_page_storage import POOL_TRIGGERS, SHARED_PAGE_CODEC
    from services.desktop.maintenance import migrate

    c, _, _, _, sid, _ = dual
    monkeypatch.setattr(source_publication_input, "PAGE_ROWS", 2)
    monkeypatch.setattr("pvi_core.workflows.source_sets.STABLE_CHUNK_MIN_ASSETS", 1)
    predict(dual)

    def insert_inline(tx, build_id, header, pages):
        tx.connection.execute(text("""
            INSERT INTO tag_source_input_pages(build_id,ordinal,data_json) VALUES(:id,:ordinal,:page)
        """), [{"id": build_id, "ordinal": i, "page": page} for i, page in enumerate(pages)])

    with monkeypatch.context() as legacy:
        legacy.setattr("pvi_core.taxonomy.adapters.repository.store_input_pages", insert_inline)
        if old_format == 9:
            legacy.setattr("pvi_core.taxonomy.source_input_artifact.encode_page", lambda page: page)
        activate(dual)
    with c.store.write() as tx:
        old = tx.connection.execute(text("SELECT build_id FROM tag_source_builds")).scalar_one()
        from alembic import command
        from alembic.config import Config

        cfg = Config()
        cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
        cfg.attributes["connection"] = tx.connection
        from execution_recipe_fixtures import restore_empty_people_0045

        restore_empty_people_0045(cfg, tx.connection)
        command.downgrade(cfg, "0037_source_build_checkpoints")
        expected = [tuple(row)[:2] for row in c.source_sets.pub.repo.source_input_pages(tx, old)]
        assert expected and any(isinstance(row[1], bytes) for row in expected) == (old_format == 10)
        for name in POOL_TRIGGERS:
            tx.connection.execute(text(f"DROP TRIGGER {name}"))
        assert not tx.connection.exec_driver_sql("SELECT 1 FROM tag_source_progress").first()
        tx.connection.exec_driver_sql("DROP TABLE tag_source_progress_parts")
        tx.connection.exec_driver_sql("DROP TABLE tag_source_progress")
        tx.connection.execute(text("DROP INDEX tag_source_input_page_digest"))
        tx.connection.execute(text("ALTER TABLE tag_source_input_pages DROP COLUMN blob_digest"))
        tx.connection.execute(text("DROP TABLE tag_source_input_blobs"))
        tx.connection.execute(text("UPDATE alembic_version SET version_num=:revision"), {"revision": old_schema})

    old_backup = tmp_path / "old-page-backup"
    assert migrate(c.settings, old_backup)["previous_schema"] == old_schema
    restore_target = tmp_path / "old-page-restored"
    service = maintenance()
    old_manifest, old_revision = service.inspect_backup(old_backup)
    assert (old_manifest["format_version"], old_revision) == (old_format, old_schema)
    service.restore(old_backup, restore_target)
    restored = build(c.settings.model_copy(update={"data_dir": restore_target}), allow_old=True)
    try:
        with restored.store.read() as tx:
            assert [tuple(row) for row in restored.source_sets.pub.repo.source_input_pages(tx, old)] == expected
            assert restored.tag_governance.projection(tx)["data"]["assets"]
    finally:
        restored.store.engine.dispose()

    with pytest.raises(RuntimeError, match="injected reference adoption failure"):
        with c.store.write() as tx:
            c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
            assert tx.connection.execute(text("SELECT count(*) FROM tag_source_input_blobs")).scalar_one() > 0
            raise RuntimeError("injected reference adoption failure")
    with c.store.write() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM tag_source_input_blobs")).scalar_one() == 0
        assert [tuple(row)[:2] for row in c.source_sets.pub.repo.source_input_pages(tx, old)] == expected
        old_input = c.source_sets.pub.frozen_input(tx, c.source_sets.pub.build(tx, old))
        queued = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
        assert c.source_sets.pub.frozen_input(tx, c.source_sets.pub.build(tx, old)) == old_input
    drain(c)
    with c.store.read() as tx:
        assert c.jobs.get(tx, queued["job_id"])["state"] == "SUCCEEDED"
        new_pages = list(c.source_sets.pub.repo.source_input_pages(tx, queued["build_id"]))
        old_shared = {row[2] for row in c.source_sets.pub.repo.source_input_pages(tx, old) if row[2] is not None}
        assert old_shared and old_shared <= {row[2] for row in new_pages}

    mixed_backup = tmp_path / "mixed-page-backup"
    service.backup(c.store, c.settings.data_dir, mixed_backup)
    manifest, _ = service.inspect_backup(mixed_backup)
    assert manifest["format_version"] == 11
    assert manifest["schema"]["required_formats"]["source_input_page_storage"] == [
        source_publication_input.PAGE_CODEC, SHARED_PAGE_CODEC,
    ]
    service.restore(mixed_backup, tmp_path / "mixed-page-restored")
    manifest["format_version"] = 10
    manifest["schema"]["required_formats"]["source_input_page_storage"].remove(SHARED_PAGE_CODEC)
    (mixed_backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    rejected = tmp_path / "rejected-page-backup"
    with pytest.raises(PVIError) as error:
        service.restore(mixed_backup, rejected)
    assert error.value.code == "BACKUP_INCOMPATIBLE"
    assert not rejected.exists()
    assert reclaim_reusable_pages(c)["retired_projections"] >= 1
    with c.store.write() as tx:
        assert list(c.source_sets.pub.repo.source_input_pages(tx, queued["build_id"])) == new_pages
        tx.connection.execute(text("DELETE FROM tag_source_input_pages WHERE build_id=:id"), {"id": queued["build_id"]})
        assert tx.connection.execute(text("SELECT count(*) FROM tag_source_input_blobs")).scalar_one() == 0


@pytest.mark.parametrize("trigger", ["tag_assignment_integrity_update", "people_face_changes_update"])
def test_missing_capacity_revision_trigger_rejects_backup(dual, tmp_path, trigger):
    from sqlalchemy import text

    from pvi_core.kernel.types import PVIError

    c, _, _, _, _, _ = dual
    with c.store.write() as tx:
        tx.connection.execute(text("DROP TRIGGER " + trigger))
    with pytest.raises(PVIError) as error:
        maintenance().backup(c.store, c.settings.data_dir, tmp_path / "bad-trigger-backup")
    assert error.value.code == "BACKUP_CORRUPT"


def test_definition_corruption_after_build_cannot_publish_bad_pointer(dual, monkeypatch):
    from pvi_core.kernel.tag_types import checksum

    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=202,
    )
    original = c.source_sets.compute

    def corrupt(*args):
        result = original(*args)
        with c.store.write() as tx:
            c.tags.repo.update(
                tx,
                "tag_source_sets",
                {"source_set_id": sid},
                {"definition_json": "{}", "checksum": checksum({})},
            )
        return result

    monkeypatch.setattr(c.source_sets, "compute", corrupt)
    drain(c)
    assert api.get("/api/jobs/" + run["job_id"]).json()["state"] == "FAILED"
    assert api.get("/api/tags/source-set-state").json()["active_source_set_id"] is None


@pytest.mark.parametrize("confirmation", [1, "true"])
def test_partial_publication_requires_boolean_consent(dual, confirmation):
    _, api, _, _, sid, _ = dual
    s = preview(dual)
    response = api.post(
        f"/api/tags/source-sets/{sid}/activate",
        headers={"Idempotency-Key": "strict-partial"},
        json=dict(
            selection_id=s["selection_id"],
            expected_activation_revision=0,
            expected_projection_id=None,
            confirm_partial=confirmation,
        ),
    )
    assert response.status_code == 422


def test_group_progress_counts_asset_source_pairs_and_cancelled_pending(dual):
    c, api, _, _, sid, _ = dual
    s = preview(dual)
    group = post(
        api, f"/api/tags/source-sets/{sid}/prediction-runs", {"selection_id": s["selection_id"]}, status=202
    )
    assert group["progress"] == dict(total_pairs=8, succeeded_pairs=0, failed_pairs=0, pending_pairs=8)
    run_worker(c, once=True)
    result = post(api, f"/api/tags/source-set-prediction-runs/{group['group_id']}/cancel", {})
    assert result["state"] == "PARTIAL"
    assert result["progress"] == dict(total_pairs=8, succeeded_pairs=4, failed_pairs=0, pending_pairs=4)
    new = post(api, f"/api/tags/source-set-prediction-runs/{group['group_id']}/retry", {}, status=202)
    drain(c)
    assert api.get(f"/api/tags/source-set-prediction-runs/{new['group_id']}").json()["progress"] == dict(
        total_pairs=8, succeeded_pairs=8, failed_pairs=0, pending_pairs=0
    )
    assert (
        api.get(f"/api/tags/source-set-prediction-runs/{group['group_id']}").json()["progress"]
        == result["progress"]
    )


def test_missing_observation_at_commit_cannot_publish(dual, monkeypatch):
    from sqlalchemy import text

    c, api, _, _, sid, _ = dual
    predict(dual)
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(selection_id=s["selection_id"], expected_activation_revision=0, expected_projection_id=None),
        status=202,
    )
    original = c.source_sets.compute

    def lose_evidence(*args):
        result = original(*args)
        with c.store.write() as tx:
            tx.connection.execute(text("DELETE FROM tag_raw_observations WHERE origin_kind='MODEL'"))
        return result

    monkeypatch.setattr(c.source_sets, "compute", lose_evidence)
    drain(c)
    job = api.get("/api/jobs/" + run["job_id"]).json()
    assert job["state"] == "FAILED"
    assert job["error"]["code"] == "TAG_ARTIFACT_INVALID"
    assert api.get("/api/tags/source-set-state").json()["active_source_set_id"] is None


def test_source_build_stage_and_unknown_version_retry_rejected(dual):
    from pvi_core.kernel.tag_types import canonical, checksum

    c, api, _, _, sid, _ = dual
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(
            selection_id=s["selection_id"],
            expected_activation_revision=0,
            expected_projection_id=None,
            confirm_partial=True,
        ),
        status=202,
    )
    job = api.get("/api/jobs/" + run["job_id"]).json()
    assert job["stage"] == "PROJECTION"
    post(api, "/api/jobs/" + run["job_id"] + "/cancel", {})
    with c.store.write() as tx:
        row = c.source_sets.pub.build(tx, run["build_id"])
        value = json.loads(row["input_json"])
        value["build_version"] = "future-unsupported"
        c.tags.repo.update(
            tx,
            "tag_source_builds",
            {"build_id": run["build_id"]},
            {"input_json": canonical(value), "checksum": checksum(value)},
        )
    response = post(api, "/api/jobs/" + run["job_id"] + "/retry", {}, status=409)
    assert response["error"]["code"] == "HANDLER_UNAVAILABLE"
    with c.store.read() as tx:
        assert c.source_sets.pub.build(tx, run["build_id"])["job_id"] == run["job_id"]


def test_revoke_during_build_preserves_pointer_and_can_publish_remaining_source(dual, monkeypatch):
    c, api, ps, _, sid, _ = dual
    predict(dual)
    activate(dual)
    before = api.get("/api/tags/source-set-state").json()
    s = preview(dual)
    run = post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        dict(
            selection_id=s["selection_id"],
            expected_activation_revision=s["activation_revision"],
            expected_projection_id=s["expected_projection_id"],
        ),
        status=202,
    )
    original = c.source_sets.compute

    def revoke(*args):
        result = original(*args)
        post(
            api,
            f"/api/tags/model-sources/{ps[0]['model_source_id']}/state",
            dict(expected_revision=1, state="REVOKED"),
        )
        return result

    monkeypatch.setattr(c.source_sets, "compute", revoke)
    drain(c)
    result = api.get("/api/tags/source-set-builds/" + run["build_id"]).json()
    assert result["state"] == "SUPERSEDED"
    after = api.get("/api/tags/source-set-state").json()
    assert not after["valid"] and after["projection_id"] == before["projection_id"]
    assert after["activation_revision"] == before["activation_revision"]
    monkeypatch.setattr(c.source_sets, "compute", original)
    one = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            conflict_groups=[],
            members=[dict(source_id=ps[1]["model_source_id"], profile_id=ps[1]["profile_id"])],
        ),
        status=201,
    )["source_set_id"]
    activate(dual, one)
    state = api.get("/api/tags/source-set-state").json()
    assert state["valid"] and state["active_source_set_id"] == one
    assert state["coverage"]["total_pairs"] == state["coverage"]["ready_pairs"] == 4
    query = api.post(
        "/api/search/tags",
        json=dict(tag_query="raw_tag:test_shape", query_schema_version=2, label_scope="EFFECTIVE"),
    )
    assert query.status_code == 200 and query.json()["count"] == 4


def test_cold_source_reader_reuses_seal_until_observation_changes(dual, monkeypatch):
    from sqlalchemy import text

    from pvi_core.kernel.types import PVIError

    c, _, _, ids, _, _ = dual
    predict(dual)
    activate(dual)
    reader = c.tag_governance.source_publications
    original = reader._scan
    scans = []

    def observe(tx, data):
        scans.append(data["projection_id"])
        yield from original(tx, data)

    monkeypatch.setattr(reader, "_scan", observe)
    reader._paged_certificate = None
    with c.store.read() as tx:
        view = c.tag_governance.projection(tx, paged=True)
        assert view["load_assets"]([ids[0]])["assets"][ids[0]]
    assert scans == []
    with c.store.write() as tx:
        tx.connection.execute(text("UPDATE tag_raw_observations SET raw_tag='changed'"))
    with c.store.read() as tx, pytest.raises(PVIError) as exc:
        c.tag_governance.projection(tx, paged=True)
    assert exc.value.code == "TAG_ARTIFACT_INVALID" and len(scans) == 1


def test_unsealed_projection_validation_coalesces_parallel_reads(dual, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import text

    from pvi_core.kernel.types import PVIError

    c, _, _, _, _, _ = dual
    predict(dual)
    activate(dual)
    reader = c.tag_governance.source_publications
    reader._paged_certificate = None
    with c.store.write() as tx:
        tx.connection.execute(text("DELETE FROM app_state WHERE name LIKE 'tag_source_read_seal:%'"))
    original = reader._scan
    entered, release = Event(), Event()

    def scan(tx, data):
        entered.set()
        assert release.wait(5)
        yield from original(tx, data)

    monkeypatch.setattr(reader, "_scan", scan)

    def read():
        with c.store.read() as tx:
            return c.tag_governance.projection(tx, paged=True)["projection_id"]

    with ThreadPoolExecutor() as pool:
        first = pool.submit(read)
        try:
            assert entered.wait(5)
            with pytest.raises(PVIError) as busy:
                read()
            assert (busy.value.code, busy.value.status) == ("TAG_PROJECTION_VALIDATING", 503)
        finally:
            release.set()
        assert first.result(timeout=5) == read()


def test_published_read_members_do_not_require_inference(dual, monkeypatch):
    c, api, _, _, _, _ = dual
    predict(dual)
    activate(dual)
    monkeypatch.setattr(c.tagging, "enabled", False)
    state = api.get("/api/tags/source-set-state").json()
    assert api.get("/api/ingest/source-context").status_code == 503
    assert state["valid"]
    assert {item["source_id"] for item in state["read_members"]} == {
        item["source_id"] for item in state["members"]
    }
    assert all(item["fingerprint"] and item["tagger_id"] for item in state["read_members"])


def test_persisted_source_postings_match_live_masks_and_restore(dual, monkeypatch, tmp_path):
    from pvi_core.kernel.types import PVIError
    from pvi_core.workflows.browse_tag_masks import PublishedMasks, published_index

    c, _, _, _, _, _ = dual
    monkeypatch.setattr("pvi_core.workflows.source_sets.MIN_PERSISTED_POSTINGS_ASSETS", 1)
    predict(dual)
    activate(dual)

    def check(container):
        governance = container.tag_governance
        with container.store.read() as tx:
            projection = governance.projection(tx, paged=True)
            assert projection["postings"]
            expected = PublishedMasks(projection)

            def unexpected_rebuild():
                raise AssertionError("the persisted index should supply the masks")

            actual = published_index(governance, tx, projection | {"asset_batches": unexpected_rebuild})
            assert actual.positions == expected.positions
            assert dict(actual.base.facts.items()) == dict(expected.base.facts.items())
            for current, rebuilt in zip(actual.base.sources, expected.base.sources, strict=True):
                for key in ("raw", "concept", "suppressed", "conflicts_raw", "conflicts_concept"):
                    assert dict(current[key].items()) == dict(rebuilt[key].items())
                assert all(current[field] == rebuilt[field] for field in ("ready", "failed", "unsupported"))
            assert {k: dict(v.items()) for k, v in actual.observed.items()} == {
                k: dict(v.items()) for k, v in expected.observed.items()
            }
            return projection["projection_id"]

    version = check(c)
    service = maintenance()
    backup = tmp_path / "postings-backup"
    service.backup(c.store, c.settings.data_dir, backup)
    settings = c.settings.model_copy(update={"data_dir": tmp_path / "postings-restored"})
    service.restore(backup, settings.data_dir)
    restored = build(settings)
    try:
        assert check(restored) == version
    finally:
        restored.store.engine.dispose()
    with (backup / "indexes/source-postings" / f"{version}.sqlite3").open("ab") as file:
        file.write(b"corrupted")
    with pytest.raises(PVIError) as exc:
        service.restore(backup, tmp_path / "postings-corrupt")
    assert exc.value.code == "BACKUP_CORRUPT"


def test_published_missing_evidence_is_not_reported_valid(dual):
    from sqlalchemy import text

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        tx.connection.execute(text("DELETE FROM tag_raw_observations WHERE origin_kind='MODEL'"))
    state = api.get("/api/tags/source-set-state").json()
    assert not state["valid"] and state["reason_code"] == "TAG_ARTIFACT_INVALID"


def test_unchanged_republication_reuses_chunks_and_reclaims_old_generation(dual, tmp_path, monkeypatch):
    c, _, _, _, sid, _ = dual
    predict(dual)
    activate(dual)
    monkeypatch.setattr("pvi_core.workflows.source_sets.STABLE_CHUNK_MIN_ASSETS", 1)
    with c.store.write() as tx:
        seeded = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
    drain(c)
    with c.store.write() as tx:
        assert c.jobs.get(tx, seeded["job_id"])["state"] == "SUCCEEDED"
        old = c.tags.sources.pointer(tx)["projection_id"]
        old_row = c.source_sets.pub.projection_record(tx, old)
        old_chunks = json.loads(old_row["data_json"])["chunks"]
        queued = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
    drain(c)
    with c.store.write() as tx:
        assert c.jobs.get(tx, queued["job_id"])["state"] == "SUCCEEDED"
        active = c.tags.sources.pointer(tx)["projection_id"]
        assert active != old
        result = c.source_sets.pub.projection_record(tx, active)
        assert json.loads(result["data_json"])["chunks"] == old_chunks
        preview = c.source_sets.pub.retired_publications(tx)
        assert preview["retired_projections"] >= 1
        assert c.source_sets.pub.projection_record(tx, old)
        c.source_sets.pub.retired_publications(tx, apply=True)
        assert c.source_sets.pub.projection_header(tx, old) is None
    ops = maintenance()
    ops.backup(c.store, c.settings.data_dir, tmp_path / "backup")
    ops.restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(c.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    try:
        with restored.store.read() as tx:
            assert restored.tags.sources.pointer(tx)["projection_id"] == active
            assert len(restored.tag_governance.projection(tx)["data"]["assets"]) == 4
    finally:
        restored.store.engine.dispose()


@pytest.mark.parametrize("legacy_storage", [False, True])
def test_reclaim_returns_pages_to_volume_and_rolls_back_failed_delete(dual, tmp_path, monkeypatch, legacy_storage):
    import sqlite3
    from contextlib import closing

    from typer.testing import CliRunner

    from pvi_core.platform.adapters.source_storage import reclaim_reusable_pages
    from services.cli import main as cli

    c, api, _, _, sid, _ = dual
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        first = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
    drain(c)
    with c.store.write() as tx:
        old_projection = c.tags.sources.pointer(tx)["projection_id"]
        second = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
    drain(c)
    with c.store.read() as tx:
        assert c.jobs.get(tx, first["job_id"])["state"] == c.jobs.get(tx, second["job_id"])["state"] == "SUCCEEDED"
        active = c.tags.sources.pointer(tx)["projection_id"]
        expected = c.tag_governance.projection(tx)["data"]["assets"]

    def search():
        payload = {
            "filter_query": "raw_tag:test_shape",
            "limit": 2,
            "prediction_scope": {"selection": "ALL_ACTIVE", "support": "ANY", "source_ids": []},
        }
        response = post(api, "/api/browse/home", payload)
        return response["total_count"], [item["asset_id"] for item in response["items"]]

    expected_search = search()
    assert expected_search[0] == 4

    if legacy_storage:
        c.store.engine.dispose()
        with closing(sqlite3.connect(c.store.path, isolation_level=None)) as db:
            db.execute("PRAGMA auto_vacuum=NONE")
            db.execute("VACUUM")
            assert db.execute("PRAGMA auto_vacuum").fetchone() == (0,)

    def fail_before_commit(*args, **kwargs):
        raise RuntimeError("test transaction rollback")

    with monkeypatch.context() as scoped:
        scoped.setattr(c.source_sets.pub.repo, "delete_source_chunks", fail_before_commit)
        with pytest.raises(RuntimeError, match="transaction rollback"):
            reclaim_reusable_pages(c)
    with c.store.read() as tx:
        assert c.source_sets.pub.projection_header(tx, old_projection)
        assert c.tags.sources.pointer(tx)["projection_id"] == active

    with closing(sqlite3.connect(c.store.path, isolation_level=None)) as db:
        assert db.execute("pragma wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    before_size = c.store.path.stat().st_size
    c.store.engine.dispose()
    monkeypatch.setattr(cli, "load_settings", lambda config: c.settings)
    command = CliRunner().invoke(cli.app, ["artifacts", "source-storage", "reclaim"])
    assert command.exit_code == 0, command.exception or command.output
    result = json.loads(command.output)
    assert result["database_rewritten"] is legacy_storage
    assert result["retired_projections"] >= 1
    assert result["database_bytes"] < before_size
    assert result["reusable_bytes"] == 0
    assert result["released_pages"] > 0
    journal = c.store.path.with_name("pvi.sqlite3-wal")
    assert not journal.exists() or journal.stat().st_size == 0
    with c.store.read() as tx:
        assert c.tag_governance.projection(tx)["data"]["assets"] == expected
        assert c.source_sets.pub.projection_header(tx, old_projection) is None
    retry = reclaim_reusable_pages(c)
    assert retry["retired_projections"] == retry["deleted"] == retry["transactions"] == 0
    assert search() == expected_search

    restored_dir = tmp_path / "reclaim-restored"
    maintenance().restore(Path(result["backup"]), restored_dir)
    restored = build(c.settings.model_copy(update={"data_dir": restored_dir}))
    try:
        with restored.store.read() as tx:
            assert restored.source_sets.pub.projection_header(tx, old_projection)
            assert restored.tag_governance.projection(tx)["data"]["assets"] == expected
    finally:
        restored.store.engine.dispose()


def test_incremental_conversion_failure_preserves_legacy_database(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from pvi_core.kernel.types import PVIError
    from pvi_core.platform.adapters import source_storage
    from pvi_core.platform.adapters.database import SCHEMA_HEAD, Database

    store = Database(tmp_path)
    store.path.parent.mkdir()
    with closing(sqlite3.connect(store.path, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE alembic_version(version_num TEXT)")
        db.execute("INSERT INTO alembic_version VALUES (?)", (SCHEMA_HEAD,))
        db.execute("CREATE TABLE facts(id INTEGER PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO facts VALUES(1, 'preserved')")
        db.execute("CREATE TABLE collection_lifecycle(operation_id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO collection_lifecycle(rowid,operation_id) VALUES(3,'first'),(7,'second')")
        db.execute("CREATE TABLE people_imports(batch_id TEXT PRIMARY KEY)")
    before = store.path.read_bytes()

    def fail_replace(*args):
        raise PermissionError("injected replacement failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(source_storage.os, "replace", fail_replace)
        with pytest.raises(PVIError) as error:
            source_storage.enable_incremental_reclaim(store)
        assert error.value.code == "SOURCE_RECLAIM_REPLACE_FAILED"
    assert store.path.read_bytes() == before
    assert source_storage.enable_incremental_reclaim(store)
    assert not source_storage.enable_incremental_reclaim(store)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT * FROM facts").fetchall() == [(1, "preserved")]


def test_incremental_reclaim_checkpoints_by_batch(dual, monkeypatch):
    import sqlite3
    from contextlib import closing

    from pvi_core.platform.adapters import source_storage

    c, *_ = dual
    with closing(sqlite3.connect(c.store.path, isolation_level=None)) as db:
        db.execute("CREATE TABLE temporary_rows(value BLOB)")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("INSERT INTO temporary_rows VALUES (zeroblob(3600))", [()] * 300)
        db.execute("DROP TABLE temporary_rows")
        free = db.execute("PRAGMA freelist_count").fetchone()[0]
    assert free > 256
    calls = []
    checkpoint = source_storage._checkpoint

    def capture(db):
        calls.append(db.execute("PRAGMA freelist_count").fetchone()[0])
        return checkpoint(db)

    monkeypatch.setattr(source_storage, "_checkpoint", capture)
    result = source_storage.reclaim_reusable_pages(c)
    assert result["reusable_pages"] == 0
    assert result["released_pages"] >= free
    assert calls[-3:] == [free - 128, free - 256, 0]



def test_bulk_tag_cleanup_publishes_removals_without_model_jobs(dual):
    from sqlalchemy import text

    c, api, profiles, ids, _, _ = dual
    predict(dual)
    activate(dual)
    payload = {"filter_query": "raw_tag:test_shape",
               "prediction_scope": {"selection": "ALL_ACTIVE", "support": "ANY", "source_ids": []}}
    assert post(api, "/api/browse/home", payload)["total_count"] == len(ids)
    before = api.get("/api/collections/scan-coverage").json()["items"][0]
    assert before["total"] == before["tags_completed"] == len(ids)
    assert [m["completed"] for m in before["models"]] == [len(ids), len(ids)]
    with c.store.read() as tx:
        jobs_before = set(tx.connection.execute(text(
            "SELECT job_id FROM jobs WHERE kind='workflows.tags.predict'"
        )).scalars())

    url = "/api/collections/all/storage/cleanup/"
    planned = post(api, url + "preview", {"kind": "tags"})
    assert planned["tagged_assets"] == len(ids)
    result = post(api, url + "confirm", {"kind": "tags", "preview": planned["preview"]})
    assert result["projection_job"]
    drain(c)
    assert post(api, "/api/browse/home", payload)["total_count"] == 0
    after = api.get("/api/collections/scan-coverage").json()["items"][0]
    assert after["total"] == len(ids) and after["tags_completed"] == 0
    assert [m["completed"] for m in after["models"]] == [0, 0]
    with c.store.read() as tx:
        job = c.jobs.get(tx, result["projection_job"])
        assert job["state"] == "SUCCEEDED" and job["payload"]["purpose"] == "collection_tag_cleanup"
        assert set(tx.connection.execute(text(
            "SELECT job_id FROM jobs WHERE kind='workflows.tags.predict'"
        )).scalars()) == jobs_before
        assert all(not c.taggers.publication_outputs(tx, profile, []) for profile in profiles)
    again = post(api, url + "preview", {"kind": "tags"})
    assert again["tagged_assets"] == 0 and not again["index_pending"]
    events = api.get("/api/system/logs", params={"module": "tags"}).json()["items"]
    assert any(row["title"] == "清理标签后的索引更新 · 已完成" and "模型推理任务为 0" in row["outcome"]
               for row in events)
    assert any(row["title"] == "清理标签预测 · 已完成" and row["collection"] == "所有合集"
               for row in events)
