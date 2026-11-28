import errno

from pvi_core.evaluation.annotation import digest
from pvi_core.evaluation.sealed_execution import EXECUTION_BUILD, compute_report
from pvi_core.kernel.types import PVIError


class SealedExecutionWorkflow:
    def __init__(self, owner, search, store, jobs):
        self.e, self.search, self.store, self.jobs = owner, search, store, jobs

    def run(self, job, stopping):
        plan_id, eid = job["payload"]["plan_id"], job["payload"]["execution_id"]
        jid, token = job["job_id"], job["lease_token"]

        def guard(tx):
            state = self.jobs.guard(tx, jid, token)
            self.e.writable(tx, plan_id)
            run = self.e.plans.one(tx, "execution_runs", execution_id=eid, plan_id=plan_id)
            if run["job_id"] != jid:
                raise PVIError("LEASE_LOST", "任务已被重试替代", 409)
            if run["build_id"] != EXECUTION_BUILD:
                raise PVIError("EXECUTION_BUILD_MISMATCH", "恢复执行需要匹配已冻结的实现版本", 409)
            self.e.plans.one(tx, "consumptions", plan_id=plan_id)
            if stopping.is_set() or state["cancel_requested"]:
                raise PVIError("EVALUATION_CANCELLED", "执行已取消，消费不释放", 409)

        try:
            with self.store.read() as tx:
                guard(tx)
                run, frozen = self.e.input(tx, plan_id, eid)
                consumed_at = self.e.plans.one(tx, "consumptions", plan_id=plan_id)["consumed_at"]
            # Only after a durable consumption exists do we read labels for computation.
            scope = self.e.scope(plan_id)
            with self.store.read() as tx:
                catalog = self.store.revision(tx)
            for asset in frozen["assets"]:
                with self.store.read() as tx:
                    guard(tx)
                proof = scope.assets.verify_annotation_preview(asset["asset_id"], "ORIGINAL")
                if proof["sha256"] != asset["asset_sha256"]:
                    raise PVIError("ASSET_NOT_AVAILABLE", "冻结素材改变", 409)
            candidates = [frozen["plan_manifest"][k] for k in ("candidate", "baseline")]
            rankings, warnings, done = {}, {}, 0
            for candidate in candidates:
                self.search.verify_fixed_pool(candidate, [a["asset_id"] for a in frozen["assets"]])
                cid = candidate["candidate_id"]
                rankings[cid], warnings[cid] = {}, {}
                for query in frozen["queries"]:
                    with self.store.read() as tx:
                        guard(tx)
                    value = self.search.rank_fixed(
                        candidate, [a["asset_id"] for a in frozen["assets"]], query["text"]
                    )
                    rankings[cid][query["query_version"]] = value["asset_ids"]
                    warnings[cid][query["query_version"]] = value["warnings"]
                    done += 1
                    with self.store.write() as tx:
                        guard(tx)
                        self.jobs.checkpoint(
                            tx, jid, token, {"processed": done, "total": 2 * len(frozen["queries"])}
                        )
            ranking = {
                "format_version": 1,
                "snapshot_checksum": run["snapshot_checksum"],
                "candidates": candidates,
                "rankings": rankings,
                "warnings": warnings,
            }
            result = {
                "format_version": 1,
                "purpose": "SEALED_RETRIEVAL",
                "execution_id": eid,
                "build_id": run["build_id"],
                "snapshot_id": run["snapshot_id"],
                "batch_checksum": frozen["batch_checksum"],
                "candidate_manifests": candidates,
                "execution_created_at": run["created_at"],
                "consumed_at": consumed_at,
                "plan_id": plan_id,
                "plan_checksum": frozen["plan_checksum"],
                "snapshot_checksum": run["snapshot_checksum"],
                "ranking_checksum": digest(ranking),
                "label_cutoff_event_seq": frozen["label_cutoff_event_seq"],
                "previous_execution_id": run["previous_execution_id"],
                "revision_reason": run["revision_reason"],
                "warnings": warnings,
                **compute_report(frozen, rankings),
            }
            with self.store.write() as tx:
                guard(tx)
                if self.store.revision(tx) != catalog:
                    raise PVIError("SNAPSHOT_CHANGED", "执行期间素材状态改变", 409)
                self.e.publish(tx, plan_id, eid, jid, ranking, result)
                self.jobs.finish(tx, jid, token, "SUCCEEDED")
        except Exception as exc:
            if isinstance(exc, PVIError) and exc.code == "LEASE_LOST":
                raise
            code = (
                "DISK_FULL"
                if isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                else getattr(exc, "code", "TASK_FAILED")
            )
            with self.store.write() as tx:
                self.jobs.finish(
                    tx,
                    jid,
                    token,
                    "CANCELLED" if code == "EVALUATION_CANCELLED" else "FAILED",
                    {"code": code, "message": "封存执行未完成；消费保留，可在计划中恢复"},
                )
                self.e.set_state(tx, plan_id, "FAILED")
                self.store.audit(
                    tx, "retrieval.execution.failed", eid, {"plan_id": plan_id, "job_id": jid, "code": code}
                )
