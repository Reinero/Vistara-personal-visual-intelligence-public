from pvi_core.kernel.types import PVIError, uid


class EvaluationWorkflows:
    def __init__(self, workbench, search, store, jobs, plans):
        self.w, self.search, self.store, self.jobs = workbench, search, store, jobs
        self.plans = plans

    def create_retrieval_plan(self, tx, data):
        candidates = [self.search.candidate(tx, data[k]) for k in ("candidate_id", "baseline_id")]
        return self.plans.create(tx, data["batch_id"], candidates)

    def check_development_search(self, tx, text):
        self.plans.governance.check_development_text(tx, text)

    def record_development_search(self, text):
        with self.store.write() as tx:
            self.plans.governance.development_text(tx, text)

    def record_development_searches(self, texts):
        unique = sorted({text for text in texts if text and text.strip()})
        purpose = self.plans.governance
        with self.store.read() as tx:
            pending = [text for text in unique if not purpose.check_development_text(tx, text)]
        # Purpose rows are permanent. Recheck missing rows in one write transaction
        # so a concurrent registration still wins before any result is exposed.
        if pending:
            with self.store.write() as tx:
                for text in pending:
                    purpose.development_text(tx, text)

    def lock_retrieval_plan(self, tx, pid, revision):
        _, manifest = self.plans.data(tx, pid)
        candidates = [
            self.search.candidate(tx, manifest[k]["candidate_id"]) for k in ("candidate", "baseline")
        ]
        return self.plans.lock(tx, pid, revision, candidates)

    def verify_retrieval_pool(self, pid):
        with self.store.read() as tx:
            row, manifest = self.plans.data(tx, pid)
            _, batch = self.plans.batch_data(tx, row["batch_id"])
        for key in ("candidate", "baseline"):
            self.search.verify_fixed_pool(manifest[key], [a["asset_id"] for a in batch["assets"]])

    def queue_rank(self, tx, pid, data):
        self.w.require_snapshot(tx, pid, data["snapshot_id"])
        candidates = [self.search.candidate(tx, cid) for cid in data["candidate_ids"]]
        if any(not c["available"] for c in candidates):
            raise PVIError("ENCODER_NOT_READY", "候选编码能力未就绪", 503)
        rid = uid()
        job = self.jobs.submit_evaluation(tx, "workflows.annotation.rank", {"project_id": pid, "run_id": rid})
        return self.w.register_rank(tx, pid, data["snapshot_id"], candidates, job["job_id"], rid)

    def retry(self, tx, previous):
        payload = previous["payload"]
        pid = payload["project_id"]
        self.w.project(tx, pid, True)
        if previous["kind"] == "evaluation.annotation.candidates":
            return self.w.queue_candidates(tx, pid, previous["job_id"])
        key, identity = self.w.retry_input(tx, previous)
        job = self.jobs.submit_evaluation(tx, previous["kind"], payload, previous["job_id"])
        self.w.rebind_task(tx, previous["kind"], identity, job["job_id"])
        return job

    def run(self, job, stopping):
        pid = job["payload"]["project_id"]
        identity = job["job_id"]
        token = job["lease_token"]

        def guard():
            with self.store.read() as tx:
                state = self.jobs.guard(tx, identity, token)
                self.w.project(tx, pid, True)
            if stopping.is_set() or state["cancel_requested"]:
                raise PVIError("EVALUATION_CANCELLED", "评测已取消", 409)

        try:
            guard()
            if job["kind"] == "evaluation.annotation.candidates":
                with self.store.write() as tx:
                    state = self.jobs.guard(tx, identity, token)
                    self.w.project(tx, pid, True)
                    if stopping.is_set() or state["cancel_requested"]:
                        raise PVIError("EVALUATION_CANCELLED", "评测已取消", 409)
                    self.w.initialize(tx, pid)
                    if stopping.is_set():
                        raise PVIError("EVALUATION_CANCELLED", "评测已取消", 409)
                    self.jobs.finish(tx, identity, token, "SUCCEEDED")
                return
            self.w.compute_ready()
            if job["kind"] == "workflows.annotation.rank":
                rid = job["payload"]["run_id"]
                with self.store.read() as tx:
                    inputs = self.w.ranking_input(tx, pid, rid)
                    manifest = inputs["manifest"]
                proof = self.w.verify_pool(pid, guard)
                candidates = inputs["candidates"]
                rankings = {}
                warnings = {}
                done = 0
                for candidate in candidates:
                    self.search.verify_candidate(candidate)
                    cid = candidate["candidate_id"]
                    rankings[cid] = {}
                    warnings[cid] = {}
                    for query in manifest["queries"]:
                        guard()
                        result = self.search.rank_fixed(
                            candidate, [a["asset_id"] for a in manifest["assets"]], query["text"]
                        )
                        expected = {a["asset_id"] for a in manifest["assets"]}
                        if len(result["asset_ids"]) != len(expected) or set(result["asset_ids"]) != expected:
                            raise PVIError("RANKINGS_INVALID", "候选未完整返回冻结图片池", 409)
                        rankings[cid][query["query_version"]] = result["asset_ids"]
                        warnings[cid][query["query_version"]] = result["warnings"]
                        done += 1
                        with self.store.write() as tx:
                            self.jobs.checkpoint(
                                tx,
                                identity,
                                token,
                                {"processed": done, "total": len(candidates) * len(manifest["queries"])},
                            )
                result = {
                    "format_version": 1,
                    "snapshot_checksum": inputs["snapshot_checksum"],
                    "candidates": candidates,
                    "rankings": rankings,
                    "warnings": warnings,
                }
            else:
                rid = job["payload"]["report_id"]
                with self.store.read() as tx:
                    result = self.w.calculate_report(tx, pid, rid)
                proof = None
            guard()
            with self.store.write() as tx:
                state = self.jobs.guard(tx, identity, token)
                self.w.project(tx, pid, True)
                if stopping.is_set() or state["cancel_requested"]:
                    raise PVIError("EVALUATION_CANCELLED", "评测已取消", 409)
                if proof and self.store.revision(tx) != proof["catalog_revision"]:
                    raise PVIError("SNAPSHOT_CHANGED", "排名期间素材状态改变，请重新核验", 409)
                self.w.publish_result(tx, pid, job["kind"], rid, identity, result)
                self.jobs.finish(tx, identity, token, "SUCCEEDED")
        except PVIError as exc:
            if exc.code != "EVALUATION_CANCELLED":
                raise
            with self.store.write() as tx:
                self.jobs.finish(tx, identity, token, "CANCELLED", {"code": exc.code, "message": exc.message})
