# ruff: noqa: F811
import json

import pytest
from test_annotations_api import post
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import sealed  # noqa: F401
from test_sealed_execution import executable, queue  # noqa: F401

from pvi_core.evaluation.annotation import digest
from services.worker.main import run_worker


def test_stale_tab_cannot_cancel_a_recovered_job(executable):
    c, api, _, root, *_ = executable
    run = queue(executable)
    path = root.removesuffix("/collection") + f"/execution-runs/{run['execution_id']}"
    post(api, path + "/cancel", {"expected_job_id": run["job_id"]})
    newer = post(api, path + "/retry", {"expected_job_id": run["job_id"]}, status=202)
    assert newer["job_id"] != run["job_id"]
    post(api, path + "/cancel", {"expected_job_id": run["job_id"]}, status=409)
    assert api.get(path).json()["state"] == "QUEUED"


@pytest.mark.parametrize(
    "field,value",
    [
        ("plan_id", "other-plan"),
        ("consumed_at", "other-time"),
        ("execution_created_at", "other-time"),
        ("previous_execution_id", "other-execution"),
        ("revision_reason", "changed explanation"),
        ("label_cutoff_event_seq", -1),
        ("models", []),
        ("release_gate", "PASS"),
    ],
)
def test_rechecks_report_identity_and_audit_bindings(executable, field, value):
    c, api, _, root, *_ = executable
    run = queue(executable)
    run_worker(c, once=True)
    base = root.removesuffix("/collection")
    path = base + f"/execution-runs/{run['execution_id']}"
    original = api.get(path).json()["result"]
    # A persisted valid JSON/checksum is not sufficient proof of correct binding.
    changed = {**original, field: value}
    with c.store.write() as tx:
        c.annotations.repo.update(
            tx,
            "reports",
            {"report_id": run["report_id"]},
            {"result_json": json.dumps(changed), "checksum": digest(changed)},
        )
    assert api.get(path).status_code == 409
    entry = api.get(base + "/execution").json()["reports"][0]
    assert entry["validity"] == "INVALID" and entry["result"] is None
    assert api.get(root).status_code == 200


def test_empty_published_report_is_invalid(executable):
    c, api, _, root, *_ = executable
    run = queue(executable)
    run_worker(c, once=True)
    with c.store.write() as tx:
        c.annotations.repo.update(
            tx, "reports", {"report_id": run["report_id"]}, {"result_json": "{}", "checksum": digest({})}
        )
    entry = api.get(root.removesuffix("/collection") + "/execution").json()["reports"][0]
    assert entry["validity"] == "INVALID" and entry["result"] is None


def test_stale_tab_retry_and_missing_job_precondition_are_rejected(executable):
    c, api, _, root, *_ = executable
    run = queue(executable)
    path = root.removesuffix("/collection") + f"/execution-runs/{run['execution_id']}"
    for action in ("cancel", "retry"):
        post(api, path + "/" + action, {}, status=422)
    post(api, path + "/cancel", {"expected_job_id": run["job_id"]})
    recovered = post(api, path + "/retry", {"expected_job_id": run["job_id"]}, "recover-one", 202)
    # A delayed identical request still resolves its original receipt.
    assert post(api, path + "/retry", {"expected_job_id": run["job_id"]}, "recover-one", 202) == recovered
    post(api, path + "/cancel", {"expected_job_id": recovered["job_id"]})
    post(api, path + "/retry", {"expected_job_id": run["job_id"]}, status=409)
    assert api.get(path).json()["job_id"] == recovered["job_id"]
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "consumptions")) == 1


def test_published_report_remains_plan_scoped_and_old_lease_cannot_publish(executable):
    from pvi_core.kernel.types import PVIError

    c, api, plan, root, *_ = executable
    run = queue(executable)
    old = c.jobs.claim("old-worker")
    # Revoke the old lease through cancellation and explicit same-input recovery.
    with c.store.write() as tx:
        c.jobs.finish(tx, old["job_id"], old["lease_token"], "FAILED")
    base = root.removesuffix("/collection")
    path = base + f"/execution-runs/{run['execution_id']}"
    post(api, path + "/retry", {"expected_job_id": old["job_id"]}, status=202)
    import threading

    with pytest.raises(PVIError, match="lease"):
        c.sealed_workflow.run(old, threading.Event())
    run_worker(c, once=True)
    assert api.get(path).json()["state"] == "SUCCEEDED"
    project = api.get(root).json()["project"]["project_id"]
    with c.store.read() as tx:
        row = c.sealed_execution.records(tx, plan["plan_id"])[0]
    ordinary = "/api/evaluation/annotation-projects/" + project
    for suffix in (
        "/reports",
        f"/reports/{run['report_id']}",
        "/ranking-runs",
        f"/ranking-runs/{row['ranking_run_id']}",
    ):
        assert api.get(ordinary + suffix).status_code == 404
    assert api.get("/api/jobs/" + row["job_id"]).json().get("payload") is None
