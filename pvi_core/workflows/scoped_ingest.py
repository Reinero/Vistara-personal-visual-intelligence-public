"""S2: import only, from immutable server selections, without prediction or full-scan finalization."""

import errno
import logging
import time
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError

TERMINAL = {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}
logger = logging.getLogger(__name__)


class ScopedIngest:
    def __init__(self, store, assets, scopes, jobs, governance):
        self.store, self.assets, self.scopes, self.jobs, self.g = store, assets, scopes, jobs, governance
        self.recovery_retry_after = {}

    def guard_auto_off(self, tx):
        require(
            not self.g.settings(tx)["auto_process_new"],
            "AUTO_PROCESS_CONFLICT",
            "关闭自动处理新图后再提交范围导入",
        )

    def guard_auto_enable(self, tx):
        require(
            not tx.connection.execute(text("""
                SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING') AND
                (kind='workflows.tags.collection_complete' OR (kind='workflows.tags.predict' AND json_extract(payload_json,'$.payload_version')=3)
                OR (kind='workflows.tags.source_set_build' AND json_extract(payload_json,'$.purpose')='manual_tag_review')) LIMIT 1
            """)).scalar()
            and not self.scopes.active_batch(tx)
            and not self.scopes.active_tag_intent(tx)
            and not (getattr(self, "scope_tags", None) and self.scope_tags.any_live(tx)),
            "SCOPE_BATCH_BUSY",
            "范围导入或标签交接仍在运行",
        )

    def decode_limits(self):
        return self.scopes.decode_limits()

    def validated(self, identity):
        with self.store.read() as tx:
            row = self.scopes.preparation(tx, identity)
        data = self.scopes.manifest(row)
        # Server-local object, never accepted from HTTP request fields.
        return {"preparation_id": identity, "manifest_hash": row["manifest_hash"], "items": data["items"]}

    def queue(self, tx, batch_id, row):
        self.guard_auto_off(tx)
        library = self.scopes.library(tx, row["library_id"])
        job = self.jobs.submit_scope_execution(tx, row["library_id"], {"batch_id": batch_id})
        self.scopes.create_attempt(tx, batch_id, job["job_id"], library["revision"], self.decode_limits())
        return job

    def verify_returned_files(self, batch_id, revision, manifest):
        with self.store.read() as tx:
            batch, attempt, _, prep = self._context(tx, batch_id)
            require(batch["revision"] == revision, "REVISION_CONFLICT")
            intent = self.scopes.intent(tx, batch_id=batch_id)
            if not intent or "review_sources" not in intent["context"] or batch["state"] != "SUCCEEDED":
                return []
            library = self.scopes.library(tx, prep["library_id"])
            require(
                not self.assets.root_recovered_since(tx, prep["library_id"], prep["library_revision"]),
                "ROOT_RELOCATED_REPREPARE",
            )
            successes = {
                r["item_id"]: r for r in self.scopes.batch_items(tx, batch_id) if r["state"] == "SUCCEEDED"
            }
            available = self.assets.annotation_availability(tx, [r["asset_id"] for r in successes.values()])
            pending = []
            for item in manifest["items"]:
                done = successes.get(item["manifest_item_id"])
                if not done or available.get(done["asset_id"], {}).get("readable"):
                    continue
                path = Path(library["root"]) / item["relative_path"]
                old = self.assets.path_state(tx, library["library_id"], path)
                if old and old["asset_id"] == done["asset_id"]:
                    pending.append((path, old["revision"], done["asset_id"], item))
        limits = {k: min(value, self.decode_limits()[k]) for k, value in attempt["decode_limits"].items()}
        verified = []
        for path, previous, aid, item in pending:
            info = self.scopes.inspect_item(library, {**prep, "decode_limits": limits}, item, lambda _: None)
            verified.append((library["library_id"], library["revision"], path, previous, aid, info))
        return verified

    def restore_verified_files(self, tx, verified, job_id):
        for lid, library_revision, path, previous, aid, info in verified:
            require(self.scopes.library(tx, lid)["revision"] == library_revision, "LIBRARY_REVISION_CONFLICT")
            current = self.assets.path_state(tx, lid, path)
            require(
                current and current["revision"] == previous and current["asset_id"] == aid,
                "FILE_REVISION_CONFLICT",
            )
            require(self.assets.record(tx, lid, path, info, job_id) == aid, "PREDICTION_INPUT_CHANGED")

    def _context(self, tx, batch_id):
        batch = self.scopes.batch(tx, batch_id)
        require(batch["current_attempt_id"], "EXECUTION_RECORD_MISSING")
        attempt = self.scopes.attempt(tx, batch["current_attempt_id"])
        job = self.jobs.get(tx, attempt["job_id"])
        prep = self.scopes.preparation(tx, batch["preparation_id"])
        return batch, attempt, job, prep

    def summary(self, tx, identity):
        batch = self.scopes.batch(tx, identity)
        prep = self.scopes.preparation(tx, batch["preparation_id"])
        counts = self.scopes.batch_counts(tx, identity)
        total = self.jobs.get(tx, prep["job_id"])["checkpoint"].get("hashed", 0)
        counts.update(total_paths=total, unprocessed=max(0, total - counts["succeeded"] - counts["failed"]))
        job = None
        if batch["current_attempt_id"]:
            _, attempt, job, _ = self._context(tx, identity)
            state = job["state"] if job["state"] not in TERMINAL else batch["state"]
            if job["state"] in TERMINAL and state not in TERMINAL:
                state = "PARTIAL" if counts["succeeded"] else job["state"]
        else:
            state = "FAILED"
        result_attempt = None
        if batch["result_id"]:
            result = self.scopes.batch_result(tx, batch["result_id"])
            require(result["batch_id"] == identity, "RESULT_MANIFEST_CORRUPT")
            result_attempt = result["attempt_id"]
        base = {
            **batch,
            "selection": prep["selection"],
            "state": state,
            "ingest_state": state,
            "tagging_state": "NOT_PLANNED",
            "publication_state": "NOT_REQUESTED",
            "library_id": prep["library_id"],
            "counts": counts,
            "result_attempt_id": result_attempt,
            "result_current": bool(
                result_attempt
                and result_attempt == batch["current_attempt_id"]
                and job
                and job["state"] in TERMINAL
            ),
            "job_id": job["job_id"] if job else None,
            "cancel_requested": bool(job and job["cancel_requested"]),
            "available_actions": {
                "cancel": {"allowed": bool(job and job["state"] not in TERMINAL)},
                "retry": {"allowed": bool(job and job["state"] in {"FAILED", "PARTIAL", "CANCELLED"})},
            },
        }
        result = self.scope_tags.decorate(tx, base) if getattr(self, "scope_tags", None) else base
        if base["ingest_state"] != "SUCCEEDED" and self.assets.root_recovered_since(
            tx, prep["library_id"], prep["library_revision"]
        ):
            result["available_actions"]["retry"] = {
                "allowed": False,
                "reason_code": "ROOT_RELOCATED_REPREPARE",
            }
        return result

    def finish(self, tx, batch, attempt, job, prep, code=None):
        # Can also settle a crashed/exhausted/cancelled job without re-reading any source.
        if batch["result_id"]:
            result = self.scopes.batch_result(tx, batch["result_id"])
            if result["attempt_id"] == attempt["attempt_id"]:
                return
        counts = self.scopes.batch_counts(tx, batch["batch_id"])
        total = self.jobs.get(tx, prep["job_id"])["checkpoint"].get("hashed", 0)
        if job["state"] == "FAILED" and not code:
            code = "JOB_FAILED_WITHOUT_DETAIL"
        cancelled = job["cancel_requested"] or job["state"] == "CANCELLED"
        incomplete = counts["succeeded"] < total
        state = (
            ("PARTIAL" if counts["succeeded"] else "CANCELLED" if cancelled else "FAILED")
            if (code or cancelled or incomplete)
            else "SUCCEEDED"
        )
        data = {
            "format_version": 1,
            "batch_id": batch["batch_id"],
            "attempt_id": attempt["attempt_id"],
            "input_hash": prep["manifest_hash"],
            "state": state,
            "error_code": code,
            "total_paths": total,
            "counts": counts,
            "items": self.scopes.batch_items(tx, batch["batch_id"]),
        }
        result_id = self.scopes.finish_batch(tx, batch["batch_id"], attempt["attempt_id"], state, code, data)
        if state == "SUCCEEDED":
            self.jobs.on_people_import(tx, batch["batch_id"], data["items"])
        if getattr(self, "scope_tags", None):
            self.scope_tags.on_result(tx, batch["batch_id"], result_id)

    def settle(self, tx, identity):
        batch, attempt, job, prep = self._context(tx, identity)
        if job["state"] in TERMINAL:
            self.finish(tx, batch, attempt, job, prep, (job["error"] or {}).get("code"))

    def reconcile(self):
        with self.store.read() as tx:
            identities = self.scopes.pending_batches(tx)
        pending = set(identities)
        self.recovery_retry_after = {
            key: value for key, value in self.recovery_retry_after.items() if key in pending
        }
        for identity in identities:
            if time.monotonic() < self.recovery_retry_after.get(identity, 0):
                continue
            try:
                with self.store.write() as tx:
                    self.settle(tx, identity)
                self.recovery_retry_after.pop(identity, None)
            except (PVIError, OSError) as exc:
                self.recovery_retry_after[identity] = time.monotonic() + 5
                logger.warning(
                    "Scope result recovery deferred for %s (%s)", identity, getattr(exc, "code", "IO_ERROR")
                )

    def cancel(self, tx, identity, revision):
        batch, attempt, job, prep = self._context(tx, identity)
        require(batch["revision"] == revision, "REVISION_CONFLICT")
        if getattr(self, "scope_tags", None):
            self.scope_tags.cancel(tx, identity)
        if job["state"] not in TERMINAL and not job["cancel_requested"]:
            self.jobs.cancel(tx, job["job_id"])
            self.scopes.control_batch(tx, identity)
        self.settle(tx, identity)
        return self.summary(tx, identity)

    def retry(self, tx, identity, revision):
        batch, attempt, job, prep = self._context(tx, identity)
        require(batch["revision"] == revision, "REVISION_CONFLICT")
        require(job["state"] in {"FAILED", "PARTIAL", "CANCELLED"}, "BATCH_NOT_RETRYABLE")
        if getattr(self, "scope_tags", None):
            intent = self.scopes.intent(tx, batch_id=identity)
            require(not self.scope_tags.live(tx, intent), "HANDOFF_BUSY")
        self.guard_auto_off(tx)
        self.scopes.check_policy(prep)
        require(
            attempt["decode_limits"]["max_pixels"] <= self.decode_limits()["max_pixels"]
            and attempt["decode_limits"]["max_bytes"] <= self.decode_limits()["max_bytes"],
            "RESOURCE_POLICY_CHANGED",
        )
        library = self.scopes.library(tx, prep["library_id"])
        require(
            not self.assets.root_recovered_since(tx, prep["library_id"], prep["library_revision"]),
            "ROOT_RELOCATED_REPREPARE",
            "根目录已重新核验或定位；旧批次保持只读，请重新预检",
        )
        require(self.scopes.root_identity(library) == prep["root_identity"], "ROOT_POLICY_VIOLATION")
        require(not self.jobs.busy(tx, prep["library_id"]), "LIBRARY_BUSY")
        self.settle(tx, identity)
        if getattr(self, "scope_tags", None) and intent:
            # Retire the previous pending result handoff before releasing the new scan.
            intent = self.scopes.intent(tx, batch_id=identity)
            if intent["current_handoff_id"]:
                h = self.scopes.handoff(tx, intent["current_handoff_id"])
                if h["state"] in {"WAITING", "QUEUED", "RUNNING", "PUBLISHING"}:
                    self.scopes.update_handoff(
                        tx, h["handoff_id"], state="CANCELLED", error_code="HANDOFF_SUPERSEDED"
                    )
            self.scopes.update_intent(tx, intent["intent_id"], cancel_requested=0, state="WAITING_INGEST")
        new = self.jobs.submit_scope_execution(tx, prep["library_id"], {"batch_id": identity}, job["job_id"])
        self.scopes.create_attempt(
            tx, identity, new["job_id"], library["revision"], self.decode_limits(), attempt["attempt_id"]
        )
        return self.summary(tx, identity)

    def run(self, job, stopping):
        job_id, token = job["job_id"], job["lease_token"]
        batch_id = job["payload"]["batch_id"]
        last_checkpoint = 0.0
        thumbs = dict.fromkeys(("thumb_digikam", "thumb_cached", "thumb_generated"), 0)

        def guard(tx):
            current = self.jobs.guard(tx, job_id, token)
            require(not current["cancel_requested"], "BATCH_CANCELLED")
            require(not stopping.is_set(), "WORKER_STOPPING")
            self.guard_auto_off(tx)
            require(
                self.scopes.library(tx, prep["library_id"])["revision"] == attempt["library_revision"],
                "REVISION_CONFLICT",
            )
            return current

        def check(_=0):
            with self.store.read() as tx:
                guard(tx)

        def checkpoint(tx):
            counts = self.scopes.batch_counts(tx, batch_id)
            total = self.jobs.get(tx, prep["job_id"])["checkpoint"].get("hashed", 0)
            self.jobs.checkpoint(
                tx,
                job_id,
                token,
                {**counts, **thumbs, "processed": counts["succeeded"] + counts["failed"], "total": total},
            )

        try:
            with self.store.read() as tx:
                batch, attempt, current, prep = self._context(tx, batch_id)
                for kind, count in tx.connection.execute(text("""
                    SELECT json_extract(details_json,'$.thumbnail'), count(*) FROM job_items
                    WHERE job_id=:job AND state='SUCCEEDED' GROUP BY 1
                """), {"job": job_id}):
                    if kind in thumbs:
                        thumbs[kind] = count
                require(attempt["job_id"] == job_id, "LEASE_LOST")
                guard(tx)
                self.scopes.check_policy(prep)
                limits = attempt["decode_limits"]
                require(
                    limits["max_pixels"] <= self.decode_limits()["max_pixels"]
                    and limits["max_bytes"] <= self.decode_limits()["max_bytes"],
                    "RESOURCE_POLICY_CHANGED",
                )
                library = self.scopes.library(tx, prep["library_id"])
            manifest = self.scopes.manifest(prep)
            for entry in manifest["items"]:
                path = Path(library["root"]) / entry["relative_path"]
                with self.store.read() as tx:
                    guard(tx)
                    old = self.scopes.batch_item(tx, batch_id, entry["manifest_item_id"])
                    if old and (old["state"] == "SUCCEEDED" or old["attempt_id"] == attempt["attempt_id"]):
                        continue
                    previous = self.assets.path_state(tx, prep["library_id"], path)
                try:
                    info = self.scopes.inspect_item(library, {**prep, "decode_limits": limits}, entry, check)
                    with self.store.write() as tx:
                        guard(tx)
                        current_file = self.assets.path_state(tx, prep["library_id"], path)
                        require(
                            (current_file or {}).get("revision") == (previous or {}).get("revision"),
                            "FILE_REVISION_CONFLICT",
                        )
                        aid = self.assets.record(tx, prep["library_id"], path, info, job_id)
                        file_id = self.assets.path_state(tx, prep["library_id"], path)["file_id"]
                        self.scopes.record_batch_item(
                            tx,
                            batch_id,
                            attempt["attempt_id"],
                            entry["manifest_item_id"],
                            "SUCCEEDED",
                            aid,
                            info.sha256,
                            file_id,
                        )
                        kind = ("thumb_digikam" if info.thumbnail_ref.startswith("digikam-")
                                else "thumb_generated" if info.thumbnail_written else "thumb_cached")
                        self.jobs.item(tx, job_id, token, entry["manifest_item_id"], "SUCCEEDED",
                                       asset_id=aid, details={"thumbnail": kind})
                        thumbs[kind] += 1
                        if time.monotonic() - last_checkpoint >= 0.25:
                            checkpoint(tx)
                            last_checkpoint = time.monotonic()
                except (PVIError, OSError) as exc:
                    code = getattr(
                        exc,
                        "code",
                        "DISK_FULL" if getattr(exc, "errno", None) == errno.ENOSPC else "PATH_UNREADABLE",
                    )
                    if code in {
                        "LEASE_LOST",
                        "BATCH_CANCELLED",
                        "WORKER_STOPPING",
                        "AUTO_PROCESS_CONFLICT",
                        "DISK_FULL",
                        "CACHE_STORAGE_INVALID",
                        "REVISION_CONFLICT",
                    }:
                        raise
                    with self.store.write() as tx:
                        guard(tx)
                        source_failure = code in {
                            "ASSET_FILE_MISSING",
                            "PATH_UNREADABLE",
                            "PATH_OUTSIDE_LIBRARY",
                            "CHANGED_DURING_READ",
                            "FILE_CHANGED_SINCE_PREVIEW",
                            "ROOT_POLICY_VIOLATION",
                            "UNSUPPORTED_FILE",
                        }
                        changed_content = previous and previous.get("asset_sha256") != entry["sha256"]
                        if (
                            previous
                            and code != "FILE_REVISION_CONFLICT"
                            and (source_failure or changed_content)
                        ):
                            self.assets.invalidate_revision(
                                tx, previous["file_id"], previous["revision"], code
                            )
                        self.scopes.record_batch_item(
                            tx,
                            batch_id,
                            attempt["attempt_id"],
                            entry["manifest_item_id"],
                            "FAILED",
                            error_code=code,
                        )
                        self.jobs.item(tx, job_id, token, entry["manifest_item_id"], "FAILED", code)
                        if time.monotonic() - last_checkpoint >= 0.25:
                            checkpoint(tx)
                            last_checkpoint = time.monotonic()
            with self.store.write() as tx:
                current = guard(tx)
                counts = self.scopes.batch_counts(tx, batch_id)
                state = (
                    "PARTIAL"
                    if counts["failed"] and counts["succeeded"]
                    else "FAILED"
                    if counts["failed"]
                    else "SUCCEEDED"
                )
                checkpoint(tx)
                self.jobs.finish(tx, job_id, token, state)
                self.finish(tx, batch, attempt, current, prep)
        except (PVIError, OSError) as exc:
            code = getattr(
                exc, "code", "DISK_FULL" if getattr(exc, "errno", None) == errno.ENOSPC else "PATH_UNREADABLE"
            )
            if code in {"LEASE_LOST", "WORKER_STOPPING"}:
                return
            if "batch" not in locals():
                raise
            with self.store.write() as tx:
                current = self.jobs.guard(tx, job_id, token)
                checkpoint(tx)
                self.jobs.finish(
                    tx,
                    job_id,
                    token,
                    "CANCELLED" if code == "BATCH_CANCELLED" else "FAILED",
                    {"code": code, "message": "范围导入未全部完成，成功项已保留"},
                )
                self.finish(tx, batch, attempt, current, prep, code)
