"""Regression guards for synthetic performance evidence; no source library access."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from scripts.benchmark_m2_d import evaluate_fixture_gate, require_fresh_queued_job, require_job_success


def measured_report():
    return {
        "worker_errors": [],
        "worker_unique_queued_job_ids": ["long-job"],
        "worker_successful_job_ids": ["long-job"],
        "results": {
            f"{load}/{mode}": {
                "successes": 100,
                "p95_ms": 100,
                "availability_errors": {},
                "worker_jobs_completed_during_mode": 0,
                "observed_running_job_ids": ["long-job"] if load == "busy" else [],
            }
            for load in ("idle", "busy")
            for mode in ("tags", "hybrid", "album_items", "album_preview")
        },
    }


def test_performance_gate_requires_complete_busy_and_idle_evidence():
    report = measured_report()
    assert evaluate_fixture_gate(report)
    del report["results"]["busy/hybrid"]
    assert not evaluate_fixture_gate(report)


@pytest.mark.parametrize("failure", ["requests", "worker", "overlap", "missing_overlap", "short", "slow"])
def test_performance_gate_cannot_hide_failures_behind_fast_successes(failure):
    report = measured_report()
    row = report["results"]["busy/tags"]
    if failure == "requests":
        row["availability_errors"] = {"PROJECTION_STALE": 50}
    elif failure == "worker":
        report["worker_errors"] = ["RuntimeError"]
    elif failure == "overlap":
        row["observed_running_job_ids"] = []
    elif failure == "missing_overlap":
        del row["observed_running_job_ids"]
    elif failure == "short":
        row["successes"] = 99
    else:
        row["p95_ms"] = 3001
    assert not evaluate_fixture_gate(report)


@pytest.mark.parametrize("state", ["FAILED", "CANCELLED", "QUEUED", "RUNNING"])
def test_worker_return_does_not_imply_success(state):
    container = SimpleNamespace(
        store=SimpleNamespace(read=lambda: nullcontext(None)),
        jobs=SimpleNamespace(get=lambda tx, job_id: {"state": state}),
    )
    with pytest.raises(RuntimeError, match=state):
        require_job_success(container, "synthetic-job")
    container.jobs.get = lambda tx, job_id: {"state": "SUCCEEDED"}
    require_job_success(container, "synthetic-job")


@pytest.mark.parametrize("state,seen", [("SUCCEEDED", set()), ("FAILED", set()), ("QUEUED", {"job"})])
def test_busy_evidence_rejects_replayed_or_nonqueued_job(state, seen):
    container = SimpleNamespace(
        store=SimpleNamespace(read=lambda: nullcontext(None)),
        jobs=SimpleNamespace(get=lambda tx, job_id: {"state": state}),
    )
    with pytest.raises(RuntimeError, match="not fresh QUEUED"):
        require_fresh_queued_job(container, "job", seen)
    container.jobs.get = lambda tx, job_id: {"state": "QUEUED"}
    fresh = set()
    require_fresh_queued_job(container, "new", fresh)
    assert fresh == {"new"}


def test_unavailable_count_is_not_a_fast_success():
    from scripts.benchmark_m2_d import response_problem

    assert (
        response_problem(
            200, {"count": None, "count_status": "UNAVAILABLE", "reason_code": "COUNT_BUDGET_EXCEEDED"}
        )
        == "COUNT_BUDGET_EXCEEDED"
    )
    assert response_problem(200, {"count": 0, "count_status": "EXACT"}) is None


def test_http_failure_remains_separate_from_success_latency():
    from scripts.benchmark_m2_d import response_problem

    assert response_problem(409, {"error": {"code": "QUERY_CONTEXT_CHANGED"}}) == "QUERY_CONTEXT_CHANGED"


def test_long_running_task_can_span_modes_and_complete_after_measurement():
    report = measured_report()
    assert all(row["worker_jobs_completed_during_mode"] == 0 for row in report["results"].values())
    assert evaluate_fixture_gate(report)
    report["worker_successful_job_ids"] = []
    assert not evaluate_fixture_gate(report)


@pytest.mark.parametrize("state", ["QUEUED", "FAILED", "SUCCEEDED", "CANCELLED"])
def test_busy_sampling_requires_running_not_queued_or_terminal(state):
    from scripts.benchmark_m2_d import observe_running_job

    container = SimpleNamespace(
        store=SimpleNamespace(read=lambda: nullcontext(None)),
        jobs=SimpleNamespace(get=lambda tx, job_id: {"state": state}),
    )
    assert observe_running_job(container, "job") is None
    container.jobs.get = lambda tx, job_id: {"state": "RUNNING"}
    assert observe_running_job(container, "job") == "job"
    assert observe_running_job(container, None) is None


def test_unfinished_background_task_invalidates_other_successful_overlap():
    report = measured_report()
    report["worker_unique_queued_job_ids"].append("unfinished")
    assert not evaluate_fixture_gate(report)
