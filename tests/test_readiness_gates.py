import copy

import pytest

from scripts.benchmark_d4_readiness import evaluate_gate


def evidence():
    return dict(
        samples=20,
        results={
            f"{load}/{mode}": dict(seconds=[1.0] * 20, p95_seconds=1.0, errors=[], running_jobs=["real-job"])
            for load in ("idle", "busy")
            for mode in ("tags", "hybrid", "candidates", "preview")
        },
        busy_jobs=["real-job"],
        worker_errors=[],
        requested_endurance_seconds=900,
        endurance=dict(seconds=901, requests=150, errors=[], rss_samples=[100_000_000, 110_000_000]),
        peak_rss=200_000_000,
        cancel=dict(observed_running=True, state="CANCELLED", seconds=0.2, pointer_unchanged=True),
    )


@pytest.mark.parametrize(
    "fault",
    [
        "missing_mode",
        "too_few",
        "errors",
        "fake_busy",
        "worker_failed",
        "short_endurance",
        "rss_growth",
        "rss_peak",
        "cancel_not_running",
        "cancel_published",
    ],
)
def test_capacity_gate_rejects_incomplete_or_failed_evidence(fault):
    good = evidence()
    assert evaluate_gate(good)
    bad = copy.deepcopy(good)
    if fault == "missing_mode":
        bad["results"].pop("idle/tags")
    elif fault == "too_few":
        bad["results"]["idle/tags"]["seconds"] = [1.0]
    elif fault == "errors":
        bad["results"]["busy/candidates"]["errors"] = ["COUNT_BUDGET_EXCEEDED"]
    elif fault == "fake_busy":
        bad["busy_jobs"] = []
    elif fault == "worker_failed":
        bad["worker_errors"] = ["FAILED"]
    elif fault == "short_endurance":
        bad["endurance"]["seconds"] = 12
    elif fault == "rss_growth":
        bad["endurance"]["rss_samples"][-1] = 400_000_000
    elif fault == "rss_peak":
        bad["peak_rss"] = 3 * 1024**3
    elif fault == "cancel_not_running":
        bad["cancel"]["observed_running"] = False
    else:
        bad["cancel"]["pointer_unchanged"] = False
    assert not evaluate_gate(bad)
