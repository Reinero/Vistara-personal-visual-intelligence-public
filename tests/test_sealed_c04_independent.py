# ruff: noqa: F811
from test_annotations_api import grade, post
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import sealed  # noqa: F401
from test_sealed_collection import freeze
from test_sealed_execution import executable, queue  # noqa: F401

from services.worker.main import run_worker


def test_execution_revision_order_survives_wall_clock_rollback(executable, monkeypatch):
    c, api, plan, root, _, _, saved, _ = executable
    first = queue(executable)
    run_worker(c, once=True)
    corrected = post(api, root + f"/events/{saved['event_id']}/correct", grade(1, 0))
    snapshot = freeze(api, root)
    monkeypatch.setattr("pvi_core.evaluation.sealed_execution.now", lambda: "2000-01-01T00:00:00+00:00")
    second = queue(
        executable, snapshot, previous_execution_id=first["execution_id"], revision_reason="人工纠正"
    )
    base = root.removesuffix("/collection")
    path = base + f"/execution-runs/{second['execution_id']}"
    first_path = base + f"/execution-runs/{first['execution_id']}"
    original = api.get(first_path).json()
    assert api.get(base).json()["state"] == "RUNNING"
    with c.store.read() as tx:
        assert c.sealed_execution.records(tx, plan["plan_id"])[-1]["execution_id"] == second["execution_id"]

    post(api, path + "/cancel", {"expected_job_id": second["job_id"]})
    assert api.get(path).json()["state"] == "CANCELLED"
    assert api.get(base).json()["state"] == "FAILED"
    resumed = post(api, path + "/retry", {"expected_job_id": second["job_id"]}, status=202)
    assert resumed["job_id"] != second["job_id"]
    assert resumed["execution_id"] == second["execution_id"]
    assert api.get(base).json()["state"] == "RUNNING"

    rank = c.search.rank_fixed
    attempted = False

    def attempt_third_revision(*args):
        nonlocal attempted
        result = rank(*args)
        if not attempted:
            attempted = True
            assert api.get(path).json()["state"] == "RUNNING"
            post(api, root + f"/events/{corrected['event_id']}/correct", grade(2, 1))
            third_snapshot = freeze(api, root)
            rejected = post(
                api,
                base + "/run",
                {
                    "snapshot_id": third_snapshot["snapshot_id"],
                    "expected_plan_revision": api.get(base).json()["revision"],
                    "confirm_consumption": True,
                    "previous_execution_id": second["execution_id"],
                    "revision_reason": "第二次人工修正",
                },
                status=409,
            )
            assert rejected["error"]["code"] == "EXECUTION_BUSY"
        return result

    monkeypatch.setattr(c.search, "rank_fixed", attempt_third_revision)
    run_worker(c, once=True)
    assert attempted
    final = api.get(path).json()
    assert final["state"] == "SUCCEEDED" and final["validity"] == "STALE"
    assert final["release_gate"] == "NOT_RUN"
    assert api.get(base).json()["state"] == "COMPLETED"
    assert api.get(first_path).json()["result"] == original["result"]
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "consumptions", plan_id=plan["plan_id"])) == 1
        assert len(c.sealed_execution.records(tx, plan["plan_id"])) == 2
