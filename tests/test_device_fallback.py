# ruff: noqa: F811
import hashlib
import json
import sqlite3
from contextlib import closing
from threading import Event

import pytest
from PIL import Image
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_model_input_provenance import evidence
from test_source_sets_d2 import activate, drain, dual, preview  # noqa: F401

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.maintenance import backup, restore
from pvi_core.vision.tagging import content_identity
from services.worker.main import run_worker


def submit(api, profile, assets, key="device-run"):
    selection = api.post(
        "/api/tags/predictions/preview-selection",
        json={"profile_id": profile["profile_id"], "asset_ids": assets},
    )
    assert selection.status_code == 200, selection.text
    frozen = selection.json()
    body = {
        "selection_id": frozen["selection_id"],
        "profile_id": profile["profile_id"],
        "expected_catalog_revision": frozen["catalog_revision"],
    }
    return post(api, "/api/tags/prediction-runs", body, key, status=202), body


def wire(c, monkeypatch, fp, faults, policy="AUTO"):
    legacy = c.tagging.factory
    calls = []
    closes = []

    def decision(m):
        if checksum(content_identity(m)) != fp:
            return None
        recipes = {
            name: {
                "version": 1,
                "fingerprint": fp,
                "device": device,
                "provider": "test",
                "dtype": dtype,
                "placement": placement,
                "runtime_versions": {"test": "1"},
                "adapter_revision": "simulated",
                "runtime_parameters": {},
            }
            for name, device, dtype, placement in (
                ("gpu", "cuda:0", "bfloat16", "GPU_ONLY"),
                ("cpu", "cpu", "float32", "CPU_ONLY"),
            )
        }
        return {
            "policy": policy,
            "selected_device": "gpu",
            "reason_code": None,
            "recipes": recipes if policy == "AUTO" else {"gpu": recipes["gpu"]},
        }

    def factory(m, *, execution_recipe=None):
        if execution_recipe is None:
            return legacy(m)
        device = execution_recipe["device"]
        faults("load", device, calls)

        class Predictor:
            def predict_with_evidence(self, raw):
                calls.append(device)
                faults("infer", device, calls)
                sha = hashlib.sha256(raw).hexdigest()
                return [0.1, 0.9], evidence({"sha256": sha}, fp, m)

            def close(self):
                closes.append(device)

        return Predictor()

    monkeypatch.setattr(c.tagging, "device_check", decision)
    monkeypatch.setattr(c.tagging, "factory", factory)
    return calls, closes


def exhausted():
    return PVIError("PREDICTOR_RESOURCE_EXHAUSTED", "injected GPU memory exhaustion", 503)


@pytest.mark.parametrize("mode", ["first", "earlier_failure", "restart", "cancel_retry", "copied_success"])
def test_n3_capacity_counts_durable_success_in_frozen_selection(tagged, mode):
    c, api, profile, _, source, _ = tagged
    for offset in range(24):
        Image.new("RGB", (40 + offset, 30), "purple").save(source / f"n3-{offset:02}.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    drain(c)
    assets = [item["asset_id"] for item in api.get("/api/assets?limit=50").json()["items"]]
    assert len(assets) == 25
    retrying = False
    job_id = None

    def faults(phase, device, calls):
        if phase != "infer":
            return
        if device == "cuda:0":
            count = calls.count(device)
            if (mode == "first") or (mode == "earlier_failure" and count == 2):
                raise exhausted()
            if mode in {"earlier_failure", "copied_success"} and count == 1:
                raise PVIError("PREDICTION_OUTPUT_INVALID", "injected item failure")
            if (mode == "copied_success" and retrying) or (
                mode in {"restart", "cancel_retry"} and count == 2
            ):
                raise exhausted()
        elif not retrying and mode == "restart":
            raise KeyboardInterrupt("interrupt after persisting CPU selection")
        elif not retrying and mode == "cancel_retry":
            with c.store.write() as tx:
                c.jobs.cancel(tx, job_id)

    def refs():
        with c.store.read() as tx:
            return c.taggers.repo.rows(tx, "tag_run_prediction_refs", run_id=queued["run_id"])

    with pytest.MonkeyPatch.context() as scope:
        calls, _ = wire(c, scope, profile["fingerprint"], faults)
        queued, body = submit(api, profile, assets)
        job_id = queued["job_id"]
        if mode == "restart":
            with pytest.raises(KeyboardInterrupt):
                c.tagging.run(c.jobs.claim("n3-before-restart"), Event())
        else:
            run_worker(c, once=True)
        prior = refs()
        initial = api.get(f"/api/jobs/{job_id}").json()
        if mode in {"first", "earlier_failure"}:
            assert initial["state"] == "FAILED"
            assert initial["error"]["code"] == "MODEL_CPU_FALLBACK_LIMIT"
            assert initial["error"]["gpu_reason"] == "PREDICTOR_RESOURCE_EXHAUSTED"
            assert not prior and "cpu" not in calls
        else:
            assert len(prior) == (24 if mode == "copied_success" else 1)
        if mode == "cancel_retry":
            assert initial["state"] == "CANCELLED"
        elif mode == "copied_success":
            assert initial["state"] == "PARTIAL"
        retrying = True
        if mode == "restart":
            c.store.begin_epoch()
        else:
            retry = post(api, f"/api/jobs/{job_id}/retry", {}, "n3-retry", status=202)
            job_id = retry["job_id"]
        run_worker(c, once=True)
        done = api.get(f"/api/jobs/{job_id}").json()
        if mode == "first":
            assert done["error"]["code"] == "MODEL_CPU_FALLBACK_LIMIT"
            assert calls == ["cuda:0", "cuda:0"] and not refs()
        else:
            assert done["state"] == "SUCCEEDED"
            final_refs = refs()
            assert {row["asset_id"] for row in final_refs} == set(assets)
            assert all(row in final_refs for row in prior)
            assert calls.count("cpu") == {"earlier_failure": 0, "copied_success": 1}.get(mode, 25)
            if mode == "restart":
                assert done["attempts"] == 2
        assert (
            post(api, "/api/tags/prediction-runs", body, "device-run", status=202)["job_id"]
            == queued["job_id"]
        )


def test_persisted_fallback_resumes_same_run_and_publishes_exact_references(dual, monkeypatch, tmp_path):
    c, api, (profile, other), assets, *_ = dual
    interrupted = True

    def faults(phase, device, calls):
        if phase == "infer" and device == "cuda:0" and calls.count(device) == 2:
            raise exhausted()
        if phase == "load" and device == "cpu" and interrupted:
            raise KeyboardInterrupt("isolated process interruption after CPU switch")

    calls, closed = wire(c, monkeypatch, profile["fingerprint"], faults)
    queued, body = submit(api, profile, assets)
    active = c.jobs.claim("before-crash")
    with pytest.raises(KeyboardInterrupt):
        c.tagging.run(active, Event())
    with c.store.read() as tx:
        state = c.taggers.device_state(tx, queued["run_id"])
        assert state["fallback_reason"] == "PREDICTOR_RESOURCE_EXHAUSTED"
        prior = c.taggers.repo.rows(tx, "tag_run_prediction_refs", run_id=queued["run_id"])
        assert len(prior) == 1
    assert closed == ["cuda:0"]
    c.store.begin_epoch()
    interrupted = False
    with monkeypatch.context() as scope:
        scope.setattr(
            c.tagging, "device_check", lambda *_: pytest.fail("a frozen run must not reselect devices")
        )
        run_worker(c, once=True)
    done = api.get(f"/api/tags/prediction-runs/{queued['run_id']}").json()
    assert done["state"] == "SUCCEEDED" and done["job_id"] == queued["job_id"]
    assert done["device_execution"]["current"]["fallback_stage"] == "INFERENCE"
    assert calls == ["cuda:0", "cuda:0", "cpu", "cpu", "cpu"]
    assert (
        post(api, "/api/tags/prediction-runs", body, "device-run", status=202)["job_id"] == queued["job_id"]
    )
    with c.store.read() as tx:
        refs = c.taggers.repo.rows(tx, "tag_run_prediction_refs", run_id=queued["run_id"])
        assert prior[0] in refs and len(refs) == len(assets)
        manifest = c.taggers.manifest(tx, profile["fingerprint"])
        # Store a competing legacy cache entry. Publication must pick the assignment, not this entry.
        competing = c.assets.detail(tx, prior[0]["asset_id"])
    output = c.taggers.prepare_output(competing, profile["fingerprint"], manifest, [0.9, 0.1])
    with c.store.write() as tx:
        c.taggers.save(tx, output)
    submit(api, other, assets, "other-source")
    drain(c)
    assert preview(dual)["coverage"]["ready_pairs"] == len(assets) * 2
    build, _ = activate(dual)
    assert build["state"] == "SUCCEEDED"
    with c.store.read() as tx:
        outputs = c.source_sets.freeze(tx, dual[4])["sources"]
        selected = next(x["outputs"] for x in outputs if x["profile"]["profile_id"] == profile["profile_id"])
        by_asset = {r["asset_id"]: r["prediction_id"] for r in selected}
        assert by_asset == {r["asset_id"]: r["prediction_id"] for r in refs}
    backup(c.store, c.settings.data_dir, tmp_path / "mixed-device")
    restore(tmp_path / "mixed-device", tmp_path / "restored")
    from pvi_core.bootstrap.container import build as reassemble

    reloaded = reassemble(c.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    try:
        with reloaded.store.read() as tx:
            assert reloaded.taggers.device_state(tx, queued["run_id"]) == state
            assert reloaded.taggers.repo.rows(tx, "tag_run_prediction_refs", run_id=queued["run_id"]) == refs
    finally:
        reloaded.store.engine.dispose()
    package = tmp_path / "mixed-device"
    db_path = package / "pvi.sqlite3"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "DELETE FROM tag_run_prediction_refs WHERE run_id=? AND asset_id=?",
            (queued["run_id"], prior[0]["asset_id"]),
        )
    package_manifest = package / "manifest.json"
    payload = json.loads(package_manifest.read_text(encoding="utf-8"))
    payload["files"]["pvi.sqlite3"] = hashlib.sha256(db_path.read_bytes()).hexdigest()
    package_manifest.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(PVIError) as tampered:
        restore(package, tmp_path / "rejected")
    assert tampered.value.code == "BACKUP_CORRUPT"
    assert not (tmp_path / "rejected").exists()


@pytest.mark.parametrize(
    "policy,mode", [("GPU_ONLY", "oom"), ("AUTO", "cancel"), ("AUTO", "input"), ("AUTO", "cpu_failure")]
)
def test_fallback_is_bounded_and_only_for_device_errors(dual, monkeypatch, policy, mode):
    c, api, (profile, _), assets, *_ = dual
    jid = None

    def faults(phase, device, calls):
        if phase != "infer":
            return
        if mode == "input":
            raise PVIError("PREDICTION_INPUT_UNSUPPORTED", "injected input issue")
        if mode == "cancel":
            with c.store.write() as tx:
                c.jobs.cancel(tx, jid)
        raise exhausted()

    calls, _ = wire(c, monkeypatch, profile["fingerprint"], faults, policy)
    queued, _ = submit(api, profile, assets[:1])
    jid = queued["job_id"]
    run_worker(c, once=True)
    read = api.get(f"/api/tags/prediction-runs/{queued['run_id']}").json()
    assert read["state"] == ("CANCELLED" if mode == "cancel" else "FAILED")
    assert calls == (["cuda:0", "cpu"] if mode == "cpu_failure" else ["cuda:0"])
    with c.store.read() as tx:
        assert not c.taggers.repo.rows(tx, "tag_run_prediction_refs", run_id=queued["run_id"])
        assert bool(c.taggers.device_state(tx, queued["run_id"])["fallback_reason"]) == (
            mode == "cpu_failure"
        )


def test_gpu_load_error_and_lease_loss_use_distinct_boundaries(dual, monkeypatch):
    c, api, (profile, _), assets, *_ = dual
    lose_lease = True

    def faults(phase, device, _):
        if phase == "load" and device == "cuda:0":
            if lose_lease:
                c.store.begin_epoch()
            raise PVIError("MODEL_GPU_UNAVAILABLE", "injected GPU initialization error", 503)

    calls, _ = wire(c, monkeypatch, profile["fingerprint"], faults)
    queued, _ = submit(api, profile, assets[:1])
    with pytest.raises(PVIError) as lost:
        c.tagging.run(c.jobs.claim("leased-worker"), Event())
    assert lost.value.code == "LEASE_LOST" and calls == []
    with c.store.read() as tx:
        assert c.taggers.device_state(tx, queued["run_id"])["fallback_reason"] is None
    lose_lease = False
    run_worker(c, once=True)
    assert calls == ["cpu"]
    view = api.get(f"/api/jobs/{queued['job_id']}").json()
    assert view["state"] == "SUCCEEDED"
    assert view["device_execution"]["current"]["fallback_reason"] == "MODEL_GPU_UNAVAILABLE"
    assert view["device_execution"]["current"]["fallback_stage"] == "LOAD"


def test_cpu_fallback_capacity_error_retains_the_gpu_reason(dual, monkeypatch):
    from pvi_core.workflows import tagging

    c, api, (profile, _), assets, *_ = dual
    monkeypatch.setattr(tagging, "CPU_FALLBACK_MAX_IMAGES", 1)

    def faults(phase, device, _):
        if phase == "infer" and device == "cuda:0":
            raise exhausted()

    calls, _ = wire(c, monkeypatch, profile["fingerprint"], faults)
    queued, _ = submit(api, profile, assets[:2])
    run_worker(c, once=True)
    result = api.get(f"/api/jobs/{queued['job_id']}").json()
    assert calls == ["cuda:0"]
    assert result["state"] == "FAILED"
    assert result["error"]["code"] == "MODEL_CPU_FALLBACK_LIMIT"
    assert result["error"]["gpu_reason"] == "PREDICTOR_RESOURCE_EXHAUSTED"


def test_cpu_allocation_failure_keeps_success_and_stops_batch(dual, monkeypatch):
    c, api, (profile, _), assets, *_ = dual

    def faults(phase, device, calls):
        if phase == "infer" and (device == "cpu" or calls.count("cuda:0") == 2):
            raise exhausted()

    calls, _ = wire(c, monkeypatch, profile["fingerprint"], faults)
    queued, _ = submit(api, profile, assets)
    run_worker(c, once=True)
    job = api.get(f"/api/jobs/{queued['job_id']}").json()
    assert job["state"] == "PARTIAL" and job["error"]["code"] == "PREDICTOR_RESOURCE_EXHAUSTED"
    assert calls == ["cuda:0", "cuda:0", "cpu"]
    with c.store.read() as tx:
        assert c.jobs.item_counts(tx, queued["job_id"])["SUCCEEDED"] == 1


def test_explicit_retry_inherits_the_frozen_cpu_choice(dual, monkeypatch):
    c, api, (profile, _), assets, *_ = dual
    failed_cpu = False

    def faults(phase, device, calls):
        nonlocal failed_cpu
        if phase == "infer" and device == "cuda:0" and calls.count(device) == 2:
            raise exhausted()
        if phase == "infer" and device == "cpu" and not failed_cpu:
            failed_cpu = True
            raise PVIError("PREDICTION_OUTPUT_INVALID", "injected CPU output error")

    calls, _ = wire(c, monkeypatch, profile["fingerprint"], faults)
    queued, _ = submit(api, profile, assets)
    run_worker(c, once=True)
    before = api.get(f"/api/jobs/{queued['job_id']}").json()
    assert before["state"] == "PARTIAL"
    retry = post(api, f"/api/jobs/{queued['job_id']}/retry", {}, "retry-device", status=202)
    run_worker(c, once=True)
    after = api.get(f"/api/jobs/{retry['job_id']}").json()
    assert after["state"] == "SUCCEEDED"
    assert after["device_execution"] == before["device_execution"]
    assert calls == ["cuda:0", "cuda:0", "cpu", "cpu", "cpu", "cpu"]


def test_source_group_exposes_member_fallback_without_changing_other_sources(dual, monkeypatch):
    c, api, (profile, other), assets, sid, *_ = dual

    def faults(phase, device, calls):
        if phase == "infer" and device == "cuda:0" and calls.count(device) == 2:
            raise exhausted()

    wire(c, monkeypatch, profile["fingerprint"], faults)
    choice = preview(dual)
    planned = post(
        api,
        f"/api/tags/source-sets/{sid}/prediction-runs",
        {"selection_id": choice["selection_id"]},
        status=202,
    )
    drain(c)
    group = api.get(f"/api/tags/source-set-prediction-runs/{planned['group_id']}").json()
    assert group["state"] == "SUCCEEDED"
    members = {row["profile_id"]: row for row in group["members"]}
    assert members[profile["profile_id"]]["device_execution"]["current"]["device"] == "cpu"
    assert "device_execution" not in members[other["profile_id"]]
    assert group["progress"]["succeeded_pairs"] == len(assets) * 2
