# ruff: noqa: F811
import errno
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_annotations_api import grade, post
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import sealed  # noqa: F401
from test_sealed_collection import confirm, freeze, ready

from pvi_core.evaluation.sealed_execution import compute_report
from services.worker.main import run_worker


@pytest.fixture
def executable(sealed):
    c, api, plan, root, q, item = ready(sealed)
    c.sealed_execution.enabled = True
    confirm(api, root, q)
    saved = post(api, root + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    snapshot = freeze(api, root)
    return c, api, plan, root, q, item, saved, snapshot


def queue(case, snapshot=None, **extra):
    _, api, plan, root, _, _, _, initial = case
    base = root.removesuffix("/collection")
    p = api.get(base).json()
    return post(
        api,
        base + "/run",
        {
            "snapshot_id": (snapshot or initial)["snapshot_id"],
            "expected_plan_revision": p["revision"],
            "confirm_consumption": True,
            **extra,
        },
        status=202,
    )


def test_consumes_before_ranking_and_publishes_atomic_report(executable, monkeypatch):
    c, api, plan, root, _, _, _, _ = executable
    run = queue(executable)
    base = root.removesuffix("/collection")
    path = base + f"/execution-runs/{run['execution_id']}"
    assert api.get(base + "/execution").json()["consumption"] == "CONSUMED"
    assert api.get(path).json()["result"] is None
    active = c.search.status()
    rank = c.search.rank_fixed

    def checked(*args):
        with c.store.read() as tx:
            assert c.retrieval_plans.repo.rows(tx, "consumptions", plan_id=plan["plan_id"])
        assert api.get(path).json()["result"] is None
        return rank(*args)

    monkeypatch.setattr(c.search, "rank_fixed", checked)
    run_worker(c, once=True)
    result = api.get(path).json()
    assert result["state"] == "SUCCEEDED" and result["validity"] == "CURRENT"
    assert result["release_gate"] == "INSUFFICIENT_EVIDENCE"  # one-image fixture, never a false PASS
    assert c.search.status()["generation_id"] == active["generation_id"]
    assert c.search.status()["index_revision"] == active["index_revision"]
    assert api.get(base).json()["state"] == "COMPLETED"
    duplicate = queue(executable)
    assert duplicate["execution_id"] == run["execution_id"]
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "consumptions")) == 1


def test_cancellation_and_disk_full_keep_consumption_and_retry_inputs(executable, monkeypatch):
    c, api, _, root, _, _, _, _ = executable
    base = root.removesuffix("/collection")
    run = queue(executable)
    path = base + f"/execution-runs/{run['execution_id']}"
    post(api, path + "/cancel", {"expected_job_id": run["job_id"]})
    assert api.get(path).json()["state"] == "CANCELLED"
    assert api.get(base + "/execution").json()["consumption"] == "CONSUMED"
    post(api, f"/api/jobs/{run['job_id']}/retry", {}, status=409)
    post(api, path + "/retry", {"expected_job_id": api.get(path).json()["job_id"]}, status=202)
    original = c.sealed_execution.publish

    def fail(*args):
        original(*args)
        raise OSError(errno.ENOSPC, "injected publication failure")

    monkeypatch.setattr(c.sealed_execution, "publish", fail)
    run_worker(c, once=True)
    failed = api.get(path).json()
    assert failed["state"] == "FAILED" and failed["result"] is None and failed["checksum"] is None
    assert failed["error"]["code"] == "DISK_FULL"
    monkeypatch.setattr(c.sealed_execution, "publish", original)
    post(api, path + "/retry", {"expected_job_id": api.get(path).json()["job_id"]}, status=202)
    run_worker(c, once=True)
    assert api.get(path).json()["state"] == "SUCCEEDED"
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "consumptions")) == 1
        assert len(c.retrieval_plans.repo.rows(tx, "execution_runs")) == 1


def test_label_revision_needs_explicit_audit_and_never_rewrites_old_report(executable):
    c, api, _, root, _, _, saved, _ = executable
    base = root.removesuffix("/collection")
    run = queue(executable)
    run_worker(c, once=True)
    path = base + f"/execution-runs/{run['execution_id']}"
    original = api.get(path).json()
    post(api, root + f"/events/{saved['event_id']}/correct", grade(1, 0))
    stale = api.get(path).json()
    assert stale["validity"] == "STALE" and stale["result"] == original["result"]
    assert stale["checksum"] == original["checksum"] and stale["release_gate"] == "NOT_RUN"
    snapshot = freeze(api, root)
    p = api.get(base).json()
    post(
        api,
        base + "/run",
        {
            "snapshot_id": snapshot["snapshot_id"],
            "expected_plan_revision": p["revision"],
            "confirm_consumption": True,
        },
        status=409,
    )
    revised = queue(
        executable, snapshot, previous_execution_id=run["execution_id"], revision_reason="纠正人工误判"
    )
    run_worker(c, once=True)
    assert api.get(base + f"/execution-runs/{revised['execution_id']}").json()["state"] == "SUCCEEDED"
    assert api.get(path).json()["result"] == original["result"]
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "consumptions")) == 1


def test_two_tabs_cannot_create_two_executions(executable):
    c, api, _, root, _, _, _, snapshot = executable
    base = root.removesuffix("/collection")
    revision = api.get(base).json()["revision"]

    def submit(key):
        return api.post(
            base + "/run",
            json={
                "snapshot_id": snapshot["snapshot_id"],
                "expected_plan_revision": revision,
                "confirm_consumption": True,
            },
            headers={"Idempotency-Key": key},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, ["run-a", "run-b"]))
    assert sorted(r.status_code for r in results) == [202, 409]
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "execution_runs")) == 1


def test_cancel_during_ranking_does_not_publish(executable, monkeypatch):
    c, api, _, root, _, _, _, _ = executable
    run = queue(executable)
    stopping = threading.Event()
    rank = c.search.rank_fixed

    def stop(*args):
        result = rank(*args)
        stopping.set()
        return result

    monkeypatch.setattr(c.search, "rank_fixed", stop)
    run_worker(c, stopping=stopping, once=True)
    report = api.get(root.removesuffix("/collection") + f"/execution-runs/{run['execution_id']}").json()
    assert report["state"] == "CANCELLED" and report["result"] is None


@pytest.mark.parametrize(
    "quality,expected", [("good", "PASS"), ("bad", "FAIL"), ("none", "INSUFFICIENT_EVIDENCE")]
)
def test_frozen_gate_protocol_with_synthetic_complete_matrix(quality, expected):
    from pvi_core.evaluation.retrieval_plans import PROTOCOL

    assets = [f"a{i}" for i in range(200)]
    queries = [
        {"query_version": f"q{i}", "language": "zh" if i % 2 else "en", "category": "OTHER"}
        for i in range(10)
    ]
    qrels = {
        q["query_version"]: {a: int(quality != "none" and i < 10) * 2 for i, a in enumerate(assets)}
        for q in queries
    }
    frozen = {
        "plan_manifest": {
            "protocol": PROTOCOL,
            "candidate": {"candidate_id": "c"},
            "baseline": {"candidate_id": "b"},
        },
        "assets": [{"asset_id": a} for a in assets],
        "queries": queries,
        "qrels": qrels,
    }
    order = assets if quality != "bad" else list(reversed(assets))
    result = compute_report(frozen, {"c": {q: order for q in qrels}, "b": {q: assets for q in qrels}})
    assert result["release_gate"] == expected


def test_partial_label_matrix_cannot_pass_by_claiming_a_large_asset_pool():
    from pvi_core.evaluation.retrieval_plans import PROTOCOL
    from pvi_core.kernel.types import PVIError

    queries = [{"query_version": f"q{i}", "language": "en", "category": "OTHER"} for i in range(10)]
    frozen = {
        "plan_manifest": {
            "protocol": PROTOCOL,
            "candidate": {"candidate_id": "c"},
            "baseline": {"candidate_id": "b"},
        },
        "assets": [{"asset_id": f"a{i}"} for i in range(200)],
        "queries": queries,
        "qrels": {q["query_version"]: {"a0": 2} for q in queries},
    }
    with pytest.raises(PVIError) as exc:
        compute_report(
            frozen,
            {
                "c": {q["query_version"]: ["a0"] for q in queries},
                "b": {q["query_version"]: ["a0"] for q in queries},
            },
        )
    assert exc.value.code == "ANNOTATION_INCOMPLETE"
