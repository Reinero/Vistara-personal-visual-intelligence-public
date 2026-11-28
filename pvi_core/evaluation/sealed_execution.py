"""Evaluation-owned consumption, frozen inputs and immutable sealed reports."""

import json

from pvi_core.evaluation.annotation import digest
from pvi_core.evaluation.annotation_service import require
from pvi_core.evaluation.retrieval import evaluate
from pvi_core.evaluation.sealed_collection import PlanAnnotations
from pvi_core.evaluation.workbench import EvaluationWorkbench
from pvi_core.kernel.types import PVIError, now, uid

KIND = "workflows.retrieval.sealed"
EXECUTION_BUILD = "sealed-retrieval-v1"


def compute_report(frozen, rankings):
    protocol = frozen["plan_manifest"]["protocol"]
    require(protocol["version"] == "m1-sealed-retrieval-v1", "PROTOCOL_UNSUPPORTED")
    qrels = frozen["qrels"]
    assets = [a["asset_id"] for a in frozen["assets"]]
    queries = [q["query_version"] for q in frozen["queries"]]
    require(
        len(set(assets)) == len(assets)
        and len(set(queries)) == len(queries)
        and set(qrels) == set(queries)
        and all(
            set(labels) == set(assets) and all(type(g) is int and g in (0, 1, 2) for g in labels.values())
            for labels in qrels.values()
        ),
        "ANNOTATION_INCOMPLETE",
        "必须是完整冻结池的人工标签矩阵",
    )
    candidates = [frozen["plan_manifest"][k] for k in ("candidate", "baseline")]
    require(set(rankings) == {c["candidate_id"] for c in candidates}, "RANKINGS_INVALID")
    models = {}
    for candidate in candidates:
        cid = candidate["candidate_id"]
        ranked = rankings[cid]
        require(
            set(ranked) == set(qrels)
            and all(len(ranked[q]) == len(qrels[q]) and set(ranked[q]) == set(qrels[q]) for q in qrels),
            "RANKINGS_INVALID",
        )
        models[cid] = {
            "overall": evaluate(ranked, qrels, protocol["k"]),
            "groups": {
                field: {
                    value: evaluate(
                        ranked,
                        {
                            q["query_version"]: qrels[q["query_version"]]
                            for q in frozen["queries"]
                            if q[field] == value
                        },
                        protocol["k"],
                    )
                    for value in sorted({q[field] for q in frozen["queries"]})
                }
                for field in ("language", "category")
            },
        }
    candidate_metrics = models[candidates[0]["candidate_id"]]["overall"]["macro"]
    baseline_metrics = models[candidates[1]["candidate_id"]]["overall"]["macro"]
    enough = (
        protocol["min_assets"] <= len(frozen["assets"]) <= protocol["max_assets"]
        and len(qrels) >= protocol["min_queries"]
        and candidate_metrics["ndcg"] is not None
    )
    gate = (
        "INSUFFICIENT_EVIDENCE"
        if not enough
        else "PASS"
        if (
            candidate_metrics["ndcg"] >= protocol["min_macro_ndcg"]
            and candidate_metrics["attainable_recall_ratio"] >= protocol["min_macro_attainable_recall_ratio"]
        )
        else "FAIL"
    )
    return {
        "models": models,
        "release_gate": gate,
        "protocol": protocol,
        "delta": {
            k: candidate_metrics[k] - baseline_metrics[k] if candidate_metrics[k] is not None else None
            for k in candidate_metrics
        },
        "asset_count": len(frozen["assets"]),
        "query_count": len(qrels),
    }


class SealedExecution:
    def __init__(self, access, jobs, enabled=False):
        self.access, self.jobs, self.enabled = access, jobs, enabled
        self.plans, self.repo, self.a = access.p, access.repo, access.a

    def scope(self, plan_id):
        return PlanAnnotations(self.access, plan_id)

    def authorize(self, tx, plan_id):
        return self.access.authorized(tx, plan_id)

    def writable(self, tx, plan_id):
        require(self.enabled, "TEST_ANNOTATION_NOT_IMPLEMENTED", "封存执行开关未开启", 503)
        project = self.authorize(tx, plan_id)
        require(not self.scope(plan_id).stopped(tx), "PLAN_REQUIRES_NEW_MATERIAL")
        return project

    def records(self, tx, plan_id):
        return self.plans.execution_records(tx, plan_id)

    def input(self, tx, plan_id, execution_id):
        project = self.authorize(tx, plan_id)
        run = self.plans.one(tx, "execution_runs", plan_id=plan_id, execution_id=execution_id)
        scope = self.scope(plan_id)
        scope.snapshot(tx, project["project_id"], run["snapshot_id"])
        row = self.a.one(
            tx, "snapshots", snapshot_id=run["snapshot_id"], project_id=project["project_id"], purpose="TEST"
        )
        require(row["checksum"] == run["snapshot_checksum"], "SNAPSHOT_INVALID")
        frozen = EvaluationWorkbench.checked_json(row["data_json"], row["checksum"], "SNAPSHOT_INVALID")
        consumed = self.plans.one(tx, "consumptions", plan_id=plan_id)
        require(
            consumed["plan_checksum"] == frozen["plan_checksum"]
            and consumed["batch_id"] == frozen["plan_manifest"]["batch_id"]
            and consumed["initial_snapshot_checksum"] == self.records(tx, plan_id)[0]["snapshot_checksum"],
            "PLAN_INVALID",
        )
        return run, frozen

    def queue(self, tx, plan_id, data):
        project = self.writable(tx, plan_id)
        require(
            data.get("snapshot_id")
            and data.get("expected_plan_revision") is not None
            and data.get("confirm_consumption") is True,
            "VALIDATION_ERROR",
            "请确认快照、版本及永久消费",
            422,
        )
        plan, _ = self.plans.data(tx, plan_id)
        require(plan["revision"] == data["expected_plan_revision"], "PLAN_REVISION_CONFLICT")
        sid = data["snapshot_id"]
        previous = self.records(tx, plan_id)
        same = next((r for r in previous if r["snapshot_id"] == sid), None)
        if same:
            return self.summary(tx, same)
        scope = self.scope(plan_id)
        snap = scope.snapshot(tx, project["project_id"], sid)
        require(snap["validity"] == "CURRENT", "SNAPSHOT_STALE")
        if previous:
            last = previous[-1]
            require(
                self.jobs.get(tx, last["job_id"])["state"] in {"SUCCEEDED", "FAILED", "CANCELLED"},
                "EXECUTION_BUSY",
            )
            require(
                data.get("previous_execution_id") == last["execution_id"]
                and bool(data.get("revision_reason", "").strip()),
                "AUDITED_REVISION_REQUIRED",
                "修订必须引用上次执行并说明原因",
            )
            require(
                scope.snapshot(tx, project["project_id"], last["snapshot_id"])["validity"] == "STALE",
                "REVISION_NOT_REQUIRED",
            )
        else:
            require(not data.get("previous_execution_id"), "INVALID_EXECUTION_PARENT")
        if not self.repo.rows(tx, "consumptions", plan_id=plan_id):
            self.repo.insert(
                tx,
                "consumptions",
                {
                    "plan_id": plan_id,
                    "batch_id": plan["batch_id"],
                    "plan_checksum": plan["checksum"],
                    "initial_snapshot_checksum": snap["checksum"],
                    "consumed_at": now(),
                },
            )
            self.a.store.audit(tx, "retrieval.consume", plan_id, {"snapshot_id": sid})
        eid, rid, report_id, stamp = uid(), uid(), uid(), now()
        job = self.jobs.submit_evaluation(tx, KIND, {"plan_id": plan_id, "execution_id": eid})
        _, pm = self.plans.data(tx, plan_id)
        self.a.repo.insert(
            tx,
            "ranking_runs",
            {
                "run_id": rid,
                "project_id": project["project_id"],
                "snapshot_id": sid,
                "candidates_json": json.dumps([pm["candidate"], pm["baseline"]]),
                "job_id": job["job_id"],
                "created_at": stamp,
            },
        )
        self.a.repo.insert(
            tx,
            "reports",
            {
                "report_id": report_id,
                "project_id": project["project_id"],
                "snapshot_id": sid,
                "run_id": rid,
                "job_id": job["job_id"],
                "created_at": stamp,
            },
        )
        row = {
            "execution_id": eid,
            "plan_id": plan_id,
            "snapshot_id": sid,
            "snapshot_checksum": snap["checksum"],
            "ranking_run_id": rid,
            "report_id": report_id,
            "job_id": job["job_id"],
            "previous_execution_id": previous[-1]["execution_id"] if previous else None,
            "revision_reason": data.get("revision_reason", ""),
            "build_id": EXECUTION_BUILD,
            "created_at": stamp,
        }
        self.repo.insert(tx, "execution_runs", row)
        self.set_state(tx, plan_id, "RUNNING")
        self.a.store.audit(
            tx,
            "retrieval.execution.queue",
            eid,
            {
                "plan_id": plan_id,
                "snapshot_id": sid,
                "previous_execution_id": row["previous_execution_id"],
                "revision_reason": row["revision_reason"],
            },
        )
        return self.summary(tx, row)

    def set_state(self, tx, plan_id, state):
        row = self.repo.rows(tx, "plans", plan_id=plan_id)[0]
        self.repo.update(tx, "plans", {"plan_id": plan_id}, {"state": state, "revision": row["revision"] + 1})

    def cancel(self, tx, plan_id, eid, expected_job_id):
        self.authorize(tx, plan_id)
        row = self.plans.one(tx, "execution_runs", plan_id=plan_id, execution_id=eid)
        require(row["job_id"] == expected_job_id, "EXECUTION_JOB_CONFLICT", "执行任务已变化，请重新读取")
        job = self.jobs.cancel(tx, row["job_id"])
        if job["state"] == "CANCELLED" and self.records(tx, plan_id)[-1]["execution_id"] == eid:
            self.set_state(tx, plan_id, "FAILED")
        self.a.store.audit(
            tx, "retrieval.execution.cancel", eid, {"plan_id": plan_id, "job_id": row["job_id"]}
        )
        return self.summary(tx, row)

    def summary(self, tx, row):
        job = self.jobs.get(tx, row["job_id"])
        return {
            k: row[k]
            for k in (
                "execution_id",
                "snapshot_id",
                "report_id",
                "job_id",
                "previous_execution_id",
                "created_at",
            )
        } | {"state": job["state"], "error": job["error"], "checkpoint": job["checkpoint"]}

    def retry(self, tx, plan_id, eid, expected_job_id):
        project = self.writable(tx, plan_id)
        row, _ = self.input(tx, plan_id, eid)
        require(row["job_id"] == expected_job_id, "EXECUTION_JOB_CONFLICT", "执行任务已变化，请重新读取")
        require(self.records(tx, plan_id)[-1]["execution_id"] == eid, "EXECUTION_SUPERSEDED")
        require(row["build_id"] == EXECUTION_BUILD, "EXECUTION_BUILD_MISMATCH")
        old = self.jobs.get(tx, row["job_id"])
        require(old["state"] in {"FAILED", "CANCELLED"}, "JOB_NOT_RETRYABLE")
        require(
            self.scope(plan_id).snapshot(tx, project["project_id"], row["snapshot_id"])["validity"]
            == "CURRENT",
            "SNAPSHOT_STALE",
        )
        job = self.jobs.submit_evaluation(tx, KIND, old["payload"], old["job_id"])
        self.repo.update(tx, "execution_runs", {"execution_id": eid}, {"job_id": job["job_id"]})
        self.a.repo.update(tx, "ranking_runs", {"run_id": row["ranking_run_id"]}, {"job_id": job["job_id"]})
        self.a.repo.update(tx, "reports", {"report_id": row["report_id"]}, {"job_id": job["job_id"]})
        self.set_state(tx, plan_id, "RUNNING")
        self.a.store.audit(
            tx, "retrieval.execution.retry", eid, {"previous_job_id": old["job_id"], "job_id": job["job_id"]}
        )
        return self.summary(tx, {**row, "job_id": job["job_id"]})

    def publish(self, tx, plan_id, eid, job_id, rankings, result):
        run, frozen = self.input(tx, plan_id, eid)
        require(run["job_id"] == job_id, "LEASE_LOST")
        consumed = self.plans.one(tx, "consumptions", plan_id=plan_id)
        require(consumed["plan_checksum"] == frozen["plan_checksum"], "PLAN_INVALID")
        for table, key, identity, value in (
            ("ranking_runs", "run_id", run["ranking_run_id"], rankings),
            ("reports", "report_id", run["report_id"], result),
        ):
            row = self.a.one(tx, table, **{key: identity})
            require(row["result_json"] is None or row["checksum"] == digest(value), "RESULT_CONFLICT")
            if row["result_json"] is None:
                self.a.repo.update(
                    tx, table, {key: identity}, {"result_json": json.dumps(value), "checksum": digest(value)}
                )
        self.set_state(tx, plan_id, "COMPLETED")
        self.a.store.audit(
            tx,
            "retrieval.execution.publish",
            eid,
            {"plan_id": plan_id, "report_id": run["report_id"], "checksum": digest(result)},
        )

    def report(self, tx, plan_id, eid):
        run, frozen = self.input(tx, plan_id, eid)
        row = self.a.one(tx, "reports", report_id=run["report_id"])
        ranking = self.a.one(tx, "ranking_runs", run_id=run["ranking_run_id"])
        require(
            row["run_id"] == run["ranking_run_id"]
            and row["snapshot_id"] == ranking["snapshot_id"] == run["snapshot_id"]
            and row["project_id"] == ranking["project_id"] == frozen["project_id"]
            and row["job_id"] == ranking["job_id"] == run["job_id"],
            "REPORT_INVALID",
        )
        result = (
            EvaluationWorkbench.checked_json(row["result_json"], row["checksum"], "REPORT_INVALID")
            if row["result_json"]
            else None
        )
        if result is not None:
            consumed = self.plans.one(tx, "consumptions", plan_id=plan_id)
            require(
                result.get("format_version") == 1
                and result.get("plan_id") == plan_id
                and result.get("consumed_at") == consumed["consumed_at"]
                and result.get("execution_created_at") == run["created_at"]
                and row["created_at"] == ranking["created_at"] == run["created_at"]
                and result.get("previous_execution_id") == run["previous_execution_id"]
                and result.get("revision_reason") == run["revision_reason"]
                and result.get("label_cutoff_event_seq") == frozen["label_cutoff_event_seq"],
                "REPORT_INVALID",
            )
            require(self.jobs.get(tx, run["job_id"])["state"] == "SUCCEEDED", "REPORT_INVALID")
            ranking_data = EvaluationWorkbench.checked_json(
                ranking["result_json"], ranking["checksum"], "RANKINGS_INVALID"
            )
            candidates = [frozen["plan_manifest"][k] for k in ("candidate", "baseline")]
            require(
                ranking_data.get("snapshot_checksum") == run["snapshot_checksum"]
                and ranking_data.get("candidates") == candidates
                and EvaluationWorkbench.candidate_data(ranking["candidates_json"]) == candidates
                and result.get("candidate_manifests") == candidates
                and result.get("protocol") == frozen["plan_manifest"]["protocol"]
                and result.get("purpose") == "SEALED_RETRIEVAL",
                "REPORT_INVALID",
            )
            require(
                result.get("snapshot_checksum") == run["snapshot_checksum"]
                and result.get("ranking_checksum") == ranking["checksum"]
                and result.get("plan_checksum") == frozen["plan_checksum"]
                and result.get("execution_id") == eid,
                "REPORT_INVALID",
            )
            require(
                result.get("build_id") == run["build_id"]
                and result.get("snapshot_id") == run["snapshot_id"]
                and result.get("batch_checksum") == frozen["batch_checksum"],
                "REPORT_INVALID",
            )
            # Validate derived metrics against the saved ranking, never rerun search.
            # A well-formed JSON/checksum alone does not prove this is a report.
            try:
                expected = compute_report(frozen, ranking_data["rankings"])
                require(all(result.get(k) == v for k, v in expected.items()), "REPORT_INVALID")
                require(result.get("warnings") == ranking_data["warnings"], "REPORT_INVALID")
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise PVIError("REPORT_INVALID", "报告或排名结构无效", 409) from exc
        validity = self.scope(plan_id).snapshot(tx, row["project_id"], run["snapshot_id"])["validity"]
        summary = self.summary(tx, run)
        return {
            **summary,
            "validity": validity,
            "checksum": row["checksum"],
            "result": result,
            "release_gate": result["release_gate"]
            if result and validity == "CURRENT" and summary["state"] == "SUCCEEDED"
            else "NOT_RUN",
        }

    def overview(self, tx, plan_id):
        self.authorize(tx, plan_id)
        plan, _ = self.plans.data(tx, plan_id)
        reports = []
        for run in self.records(tx, plan_id):
            try:
                reports.append(self.report(tx, plan_id, run["execution_id"]))
            except PVIError as exc:
                reports.append(
                    {
                        **self.summary(tx, run),
                        "validity": "INVALID",
                        "result": None,
                        "release_gate": "NOT_RUN",
                        "error": {"code": exc.code},
                    }
                )
        return {
            "enabled": self.enabled,
            "plan_revision": plan["revision"],
            "plan_state": self.plans.view(tx, plan_id)["state"],
            "consumption": "CONSUMED" if self.repo.rows(tx, "consumptions", plan_id=plan_id) else "RESERVED",
            "reports": reports,
        }
