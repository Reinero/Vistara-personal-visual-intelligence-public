# ruff: noqa: F811
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import text
from test_annotations_api import grade, post
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import sealed  # noqa: F401
from test_sealed_execution import executable, queue  # noqa: F401

from pvi_core.bootstrap.container import build, maintenance
from services.worker.main import run_worker


def test_process_exit_rolls_back_report_and_resumes_same_consumption(executable, tmp_path):
    c, api, plan, root, _, _, _, _ = executable
    run = queue(executable)
    code = """
import os,sys
from pathlib import Path
from test_visual_search import configured
from services.worker.main import run_worker
c=configured(Path(sys.argv[1]))
c.sealed_execution.enabled=True
publish=c.sealed_execution.publish
def crash(*args):
    publish(*args)
    os._exit(27)
c.sealed_execution.publish=crash
run_worker(c,once=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=30,
    )
    assert result.returncode == 27
    path = root.removesuffix("/collection") + f"/execution-runs/{run['execution_id']}"
    assert api.get(path).json()["result"] is None
    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE jobs SET lease_until=:t WHERE job_id=:j"), {"t": time.time() - 1, "j": run["job_id"]}
        )
    run_worker(c, once=True)
    assert api.get(path).json()["state"] == "SUCCEEDED"
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "consumptions", plan_id=plan["plan_id"])) == 1


def test_label_edit_during_run_can_only_publish_stale_history(executable, monkeypatch):
    c, api, _, root, _, _, saved, _ = executable
    run = queue(executable)
    rank = c.search.rank_fixed
    changed = False

    def interleave(*args):
        nonlocal changed
        result = rank(*args)
        if not changed:
            changed = True
            post(api, root + f"/events/{saved['event_id']}/correct", grade(1, 0))
        return result

    monkeypatch.setattr(c.search, "rank_fixed", interleave)
    run_worker(c, once=True)
    report = api.get(root.removesuffix("/collection") + f"/execution-runs/{run['execution_id']}").json()
    assert report["state"] == "SUCCEEDED" and report["validity"] == "STALE"
    assert report["release_gate"] == "NOT_RUN"
    assert next(iter(report["result"]["models"].values()))["overall"]["macro"]["ndcg"] == 1


def test_report_receipt_authority_and_backup_restore(executable, tmp_path):
    c, api, plan, root, _, _, _, snapshot = executable
    base = root.removesuffix("/collection")
    revision = api.get(base).json()["revision"]
    payload = {
        "snapshot_id": snapshot["snapshot_id"],
        "expected_plan_revision": revision,
        "confirm_consumption": True,
    }
    run = post(api, base + "/run", payload, "durable-run", 202)
    run_worker(c, once=True)
    original = api.get(base + f"/execution-runs/{run['execution_id']}").json()
    assert post(api, base + "/run", payload, "durable-run", 202)["execution_id"] == run["execution_id"]
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "sealed-execution-backup")
    maintenance().restore(tmp_path / "sealed-execution-backup", tmp_path / "sealed-execution-restored")
    restored = build(c.settings.model_copy(update={"data_dir": tmp_path / "sealed-execution-restored"}))
    with restored.store.read() as tx:
        report = restored.sealed_execution.report(tx, plan["plan_id"], run["execution_id"])
        assert report["result"] == original["result"] and report["checksum"] == original["checksum"]
        assert restored.retrieval_plans.repo.rows(tx, "consumptions", plan_id=plan["plan_id"])
    restored.store.engine.dispose()
    c.annotations.enabled = False
    receipt = api.post(
        "/api/operations/resolve",
        json={"method": "POST", "path": base + "/run", "idempotency_key": "durable-run"},
    )
    assert receipt.status_code == 503
    assert api.get(base + f"/execution-runs/{run['execution_id']}").status_code == 503


def test_corrupt_report_does_not_publish_or_block_collection(executable):
    c, api, _, root, _, _, _, _ = executable
    run = queue(executable)
    run_worker(c, once=True)
    with c.store.write() as tx:
        c.annotations.repo.update(tx, "reports", {"report_id": run["report_id"]}, {"result_json": "{}"})
    base = root.removesuffix("/collection")
    assert api.get(base + f"/execution-runs/{run['execution_id']}").status_code == 409
    overview = api.get(base + "/execution").json()
    assert overview["reports"][0]["validity"] == "INVALID" and overview["reports"][0]["result"] is None
    assert api.get(root).status_code == 200


def test_switch_disabled_after_queue_fails_without_releasing_consumption(executable):
    c, api, _, root, _, _, _, _ = executable
    run = queue(executable)
    c.sealed_execution.enabled = False
    run_worker(c, once=True)
    result = api.get(root.removesuffix("/collection") + f"/execution-runs/{run['execution_id']}").json()
    assert result["state"] == "FAILED" and result["result"] is None
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "consumptions")


@pytest.mark.parametrize(
    "change,status",
    [
        ({"confirm_consumption": False}, 422),
        ({"snapshot_id": "foreign"}, 404),
        ({"candidate_id": "replacement"}, 422),
    ],
)
def test_rejected_execution_does_not_consume(executable, change, status):
    c, api, _, root, _, _, _, snapshot = executable
    base = root.removesuffix("/collection")
    post(
        api,
        base + "/run",
        {
            "snapshot_id": snapshot["snapshot_id"],
            "expected_plan_revision": 2,
            "confirm_consumption": True,
            **change,
        },
        status=status,
    )
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []


def test_consumed_batch_cannot_be_reopened_by_another_plan(executable):
    c, api, plan, root, _, _, _, _ = executable
    original = queue(executable)
    run_worker(c, once=True)
    base = root.removesuffix("/collection")
    info = api.get(base).json()
    other = post(
        api,
        "/api/evaluation/retrieval-plans",
        {
            "batch_id": info["batch_id"],
            "candidate_id": info["baseline"]["candidate_id"],
            "baseline_id": info["candidate"]["candidate_id"],
        },
        status=201,
    )
    other_base = "/api/evaluation/retrieval-plans/" + other["plan_id"]
    post(api, other_base + "/lock", {"expected_revision": 1})
    post(
        api,
        other_base + "/annotation-project",
        {"expected_revision": 2, "confirm_reservation": True},
        status=409,
    )
    assert api.get(other_base + f"/execution-runs/{original['execution_id']}").status_code == 404
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "consumptions")) == 1


def test_execution_migration_preserves_existing_reservations(tmp_path):
    from alembic import command
    from alembic.config import Config

    from pvi_core.platform.adapters.database import Database

    store = Database(tmp_path / "legacy-reservations")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0008_sealed_collection")
        conn.exec_driver_sql(
            "INSERT INTO retrieval_batches(batch_id,manifest_json,checksum,asset_count,query_count,created_at) VALUES('b','{}','hash',1,1,'before')"
        )
        conn.exec_driver_sql(
            "INSERT INTO retrieval_plans VALUES('p','b','LOCKED',2,'{}','hash','before','before')"
        )
        conn.exec_driver_sql("INSERT INTO retrieval_batch_uses VALUES('b','p','before')")
        conn.exec_driver_sql("INSERT INTO retrieval_material_uses VALUES('material','p','before')")
    store.initialize()
    with store.read() as tx:
        assert tx.connection.exec_driver_sql("SELECT * FROM retrieval_batch_uses").all() == [
            ("b", "p", "before")
        ]
        assert tx.connection.exec_driver_sql("SELECT state,revision,checksum FROM retrieval_plans").all() == [
            ("LOCKED", 2, "hash")
        ]
        assert tx.connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
    store.engine.dispose()


def test_exhausted_lease_is_shown_failed_and_can_resume_without_new_consumption(executable):
    c, api, _, root, _, _, _, _ = executable
    run = queue(executable)
    c.jobs.claim("interrupted-worker")
    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE jobs SET attempts=:n,lease_until=:t WHERE job_id=:j"),
            {"n": c.settings.jobs.max_attempts, "t": time.time() - 1, "j": run["job_id"]},
        )
    run_worker(c, once=True)
    base = root.removesuffix("/collection")
    assert api.get(base).json()["state"] == "FAILED"
    assert api.get(base + "/execution").json()["plan_state"] == "FAILED"
    post(
        api,
        base + f"/execution-runs/{run['execution_id']}/retry",
        {"expected_job_id": run["job_id"]},
        status=202,
    )
    run_worker(c, once=True)
    assert api.get(base).json()["state"] == "COMPLETED"
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "consumptions")) == 1
