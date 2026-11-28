"""Adversarial B task publication and immutable ranking binding regressions."""

import json
import threading
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_annotation_workbench import activate, freeze, group_ready
from test_annotations_api import P, grade, post, prepared
from test_visual_search import configured

from services.api.app import create_app
from services.worker.main import run_worker


@pytest.fixture
def ranked_project(tmp_path):
    c = configured(tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    Image.new("RGB", (32, 32), "blue").save(source / "blue.png")
    with TestClient(create_app(c, "test")) as api:
        api.headers["Authorization"] = "Bearer test"
        pid, _, item, _ = prepared(c, api, source)
        base = P + "/" + pid
        post(api, base + f"/items/{item['item_id']}/judgments", grade(0), status=201)
        activate(api, pid)
        group_ready(c, api, pid)
        snap = freeze(api, pid)
        cid = api.get("/api/evaluation/retrieval-candidates").json()["items"][0]["candidate_id"]
        run = post(
            api,
            base + "/ranking-runs",
            {"snapshot_id": snap["snapshot_id"], "candidate_ids": [cid]},
            status=202,
        )
        yield c, api, pid, snap, cid, run
    c.store.engine.dispose()


def test_candidate_cancel_during_generation_rolls_back(container, client, source, monkeypatch):
    pid, _, _, _ = prepared(container, client, source)
    with container.store.write() as tx:
        container.evaluation.repo.update(tx, "cluster_state", {"project_id": pid}, {"candidate_ready": 0})
    base = P + "/" + pid
    before = client.get(base + "/clusters").json()
    job = post(client, base + "/clusters/prepare", {}, status=202)
    stopping = threading.Event()
    initialize = container.evaluation.initialize

    def stop_after_generation(*args, **kwargs):
        initialize(*args, **kwargs)
        stopping.set()

    monkeypatch.setattr(container.evaluation, "initialize", stop_after_generation)
    run_worker(container, stopping=stopping, once=True)
    assert client.get(f"/api/jobs/{job['job_id']}").json()["state"] == "CANCELLED"
    after = client.get(base + "/clusters").json()
    assert not after["candidate_ready"]
    assert after["cluster_revision"] == before["cluster_revision"]
    monkeypatch.setattr(container.evaluation, "initialize", initialize)
    post(client, f"/api/jobs/{job['job_id']}/retry", {}, status=202)
    run_worker(container, once=True)
    assert client.get(base + "/clusters").json()["candidate_ready"]


@pytest.mark.parametrize("kind", ["rank", "report"])
def test_archive_between_last_read_guard_and_publication(ranked_project, monkeypatch, kind):
    c, api, pid, snap, cid, run = ranked_project
    base = P + "/" + pid
    task = run
    if kind == "report":
        run_worker(c, once=True)
        task = post(
            api,
            base + "/reports",
            {"snapshot_id": snap["snapshot_id"], "registered_candidate_ids": [cid]},
            status=202,
        )
    original_write = c.store.write
    original_project = c.evaluation.project
    arm = False
    guard_reads = 0

    def project(tx, identity, write=False):
        nonlocal arm, guard_reads
        value = original_project(tx, identity, write)
        if write:
            guard_reads += 1
            # Initial guard, per-asset guard, per-query guard, final guard (rank).
            # Reports have only the initial and final guards.
            if guard_reads == (4 if kind == "rank" else 2):
                arm = True
        return value

    @contextmanager
    def archive_before_write():
        nonlocal arm
        if arm:
            arm = False
            with original_write() as tx:
                p = c.annotations.base(tx, pid)
                c.annotations.transition(tx, pid, "archive", {"expected_revision": p["revision"]})
        with original_write() as tx:
            yield tx

    monkeypatch.setattr(c.evaluation, "project", project)
    monkeypatch.setattr(c.store, "write", archive_before_write)
    run_worker(c, once=True)
    job = api.get(f"/api/jobs/{task['job_id']}").json()
    assert job["state"] == "FAILED"
    assert job["error"]["code"] == "PROJECT_STATE_CONFLICT"
    with c.store.read() as tx:
        row = c.evaluation.task_object(
            tx,
            pid,
            "workflows.annotation.rank" if kind == "rank" else "evaluation.annotation.report",
            task["run_id"] if kind == "rank" else task["report_id"],
        )
        assert row["result_json"] is None


def test_ranking_candidate_binding_corruption_is_isolated(ranked_project):
    c, api, pid, _, _, run = ranked_project
    run_worker(c, once=True)
    with c.store.write() as tx:
        row, _ = c.evaluation.run_data(tx, pid, run["run_id"])
        candidates = json.loads(row["candidates_json"])
        candidates[0]["encoder_fingerprint"] = "mismatched-valid-input"
        c.evaluation.repo.update(
            tx, "ranking_runs", {"run_id": run["run_id"]}, {"candidates_json": json.dumps(candidates)}
        )
    base = P + "/" + pid
    assert api.get(base + "/ranking-runs").json()["items"][0]["validity"] == "INVALID"
    assert api.get(base).status_code == 200
    assert not api.get(base).json()["available_actions"]["report"]["allowed"]


@pytest.mark.parametrize("kind", ["rank", "report"])
def test_disk_full_publication_rolls_back_and_retry_preserves_input(ranked_project, monkeypatch, kind):
    import errno

    c, api, pid, snap, cid, run = ranked_project
    base = P + "/" + pid
    task = run
    if kind == "report":
        run_worker(c, once=True)
        task = post(
            api,
            base + "/reports",
            {"snapshot_id": snap["snapshot_id"], "registered_candidate_ids": [cid]},
            status=202,
        )
    publish = c.evaluation.publish_result
    attempted = []

    def no_space(*args):
        attempted.append(args[-1])
        publish(*args)
        raise OSError(errno.ENOSPC, "injected disk full before commit")

    monkeypatch.setattr(c.evaluation, "publish_result", no_space)
    run_worker(c, once=True)
    path = base + (f"/ranking-runs/{task['run_id']}" if kind == "rank" else f"/reports/{task['report_id']}")
    failed = api.get(path).json()
    assert failed["state"] == "FAILED" and failed["checksum"] is None
    assert failed["error"]["code"] == "DISK_FULL"
    monkeypatch.setattr(c.evaluation, "publish_result", publish)
    post(api, f"/api/jobs/{task['job_id']}/retry", {}, status=202)
    run_worker(c, once=True)
    recovered = api.get(path).json()
    assert recovered["state"] == "SUCCEEDED"
    from pvi_core.evaluation.annotation import digest

    assert recovered["checksum"] == digest(attempted[0])
    assert api.get(base + f"/snapshots/{snap['snapshot_id']}").json()["checksum"] == snap["checksum"]


def test_report_label_change_during_calculation_publishes_only_stale_frozen_evidence(
    ranked_project, monkeypatch
):
    c, api, pid, snap, cid, _ = ranked_project
    base = P + "/" + pid
    run_worker(c, once=True)
    task = post(
        api,
        base + "/reports",
        {"snapshot_id": snap["snapshot_id"], "registered_candidate_ids": [cid]},
        status=202,
    )
    calculate = c.evaluation.calculate_report
    frozen = []

    def edit_after_calculation(*args):
        result = calculate(*args)
        frozen.append(result)
        item = api.get(base + "/items").json()["items"][0]
        post(api, base + f"/events/{item['current_effective_event_id']}/correct", grade(item["revision"], 0))
        return result

    monkeypatch.setattr(c.evaluation, "calculate_report", edit_after_calculation)
    run_worker(c, once=True)
    report = api.get(base + f"/reports/{task['report_id']}").json()
    assert report["state"] == "SUCCEEDED" and report["validity"] == "STALE"
    assert report["result"] == frozen[0] and report["release_gate"] == "NOT_RUN"
    post(
        api,
        base + "/reports",
        {"snapshot_id": snap["snapshot_id"], "registered_candidate_ids": [cid]},
        status=409,
    )
