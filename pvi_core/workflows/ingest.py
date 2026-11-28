import hashlib
import json
import tempfile
from contextlib import ExitStack
from pathlib import Path

from pvi_core.kernel.types import PVIError


class LibraryWorkflows:
    def __init__(self, store, assets, jobs, indexing=None):
        self.store, self.assets, self.jobs = store, assets, jobs
        self.indexing = indexing

    def queue(self, tx, library_id, force_verify=False, retry_of=None, *, catalog_only=False):
        library = self.assets.library(tx, library_id)
        if not library["enabled"]:
            raise PVIError("LIBRARY_DISABLED", "Enable the library before scanning", 409)
        return self.jobs.submit(
            tx,
            library_id,
            {
                "library_id": library_id,
                "force_verify": force_verify,
                "payload_version": 1,
                "plan_visual": self.indexing is not None and not catalog_only,
                **({"catalog_only": True} if catalog_only else {}),
            },
            retry_of,
        )

    def set_enabled(self, tx, library_id, enabled, revision):
        busy = self.jobs.busy(tx, library_id)
        if busy:
            raise PVIError("LIBRARY_BUSY", "Wait for or cancel the active scan", 409, job_id=busy)
        library = self.assets.library(tx, library_id)
        if enabled and not library["retired_at"]:
            self.assets.validate_root(library["root"])
        return self.assets.set_enabled(tx, library_id, enabled, revision)

    def run(self, job, stopping):
        identity, token = job["job_id"], job["lease_token"]
        with self.store.read() as tx:
            library = self.assets.library(tx, job["library_id"])
        root = Path(library["root"])
        counts = dict(job["checkpoint"] or {"processed": 0, "succeeded": 0, "failed": 0, "skipped": 0})
        resources = ExitStack()
        try:
            if not library["enabled"]:
                raise PVIError("LIBRARY_DISABLED", "Library is disabled", 409)
            paths = self.assets.walk(root)
            if job["payload"].get("catalog_only"):
                # Keep discovery order and preflight error semantics while spilling
                # the exact worklist to disk. A restarted lease rediscovers safely.
                manifest = resources.enter_context(
                    tempfile.TemporaryFile(mode="w+t", encoding="utf-8", dir=self.store.path.parent)
                )
                total = 0
                for total, path in enumerate(paths, start=1):
                    if stopping.is_set():
                        return
                    if total % 128 == 1:
                        with self.store.read() as tx:
                            cancelled = self.jobs.guard(tx, identity, token)["cancel_requested"]
                        if cancelled:
                            with self.store.write() as tx:
                                self.jobs.finish(tx, identity, token, "CANCELLED")
                            return
                    manifest.write(json.dumps(str(path), ensure_ascii=False) + "\n")
                manifest.seek(0)
                paths = (Path(json.loads(line)) for line in manifest)
                counts["total"] = total
                with self.store.write() as tx:
                    self.jobs.checkpoint(tx, identity, token, counts)
            for path in paths:
                key = "SCAN:" + hashlib.sha256(str(path).encode()).hexdigest()
                with self.store.read() as tx:
                    state = self.jobs.guard(tx, identity, token)
                    old_state = self.jobs.item_state(tx, identity, key)
                if stopping.is_set() or state["cancel_requested"]:
                    with self.store.write() as tx:
                        self.jobs.finish(tx, identity, token, "CANCELLED")
                    return

                def count_result(new_state):
                    mapping = {"SUCCEEDED": "succeeded", "FAILED": "failed", "SKIPPED": "skipped"}
                    if old_state in mapping:
                        counts[mapping[old_state]] -= 1
                    else:
                        counts["processed"] += 1
                    counts[mapping[new_state]] += 1

                if path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
                    count_result("SKIPPED")
                    with self.store.write() as tx:
                        self.jobs.item(tx, identity, token, key, "SKIPPED", "UNSUPPORTED_FORMAT")
                        self.jobs.checkpoint(tx, identity, token, counts)
                    continue
                try:
                    if not job["payload"].get("force_verify") or (
                        job["retry_of"] and not job["payload"].get("catalog_only")
                    ):
                        with self.store.write() as tx:
                            self.jobs.guard(tx, identity, token)
                            reused = self.assets.reuse(tx, job["library_id"], path, token)
                            if reused:
                                self.jobs.item(tx, identity, token, key, "SUCCEEDED", asset_id=reused)
                                count_result("SUCCEEDED")
                                self.jobs.checkpoint(tx, identity, token, counts)
                        if reused:
                            continue
                    info = self.assets.inspect(path, root)
                    with self.store.write() as tx:
                        self.jobs.guard(tx, identity, token)
                        asset_id = self.assets.record(tx, job["library_id"], path, info, token)
                        self.jobs.item(tx, identity, token, key, "SUCCEEDED", asset_id=asset_id)
                        count_result("SUCCEEDED")
                        self.jobs.checkpoint(tx, identity, token, counts)
                except PVIError as exc:
                    if exc.code == "LEASE_LOST":
                        raise
                    count_result("FAILED")
                    with self.store.write() as tx:
                        self.jobs.guard(tx, identity, token)
                        self.assets.failed_file(tx, job["library_id"], path, exc.code, token)
                        self.jobs.item(tx, identity, token, key, "FAILED", exc.code)
                        self.jobs.checkpoint(tx, identity, token, counts)
            with self.store.write() as tx:
                state = self.jobs.guard(tx, identity, token)
                if state["cancel_requested"] or stopping.is_set():
                    self.jobs.finish(tx, identity, token, "CANCELLED")
                    return
                self.assets.finish_scan(tx, job["library_id"], token)
                final = (
                    "PARTIAL"
                    if counts["failed"] and counts["succeeded"]
                    else "FAILED"
                    if counts["failed"]
                    else "SUCCEEDED"
                )
                if not self.indexing or not job["payload"].get("plan_visual"):
                    self.jobs.finish(tx, identity, token, final)
            if self.indexing and job["payload"].get("plan_visual"):
                self.indexing.run(job, stopping, counts)
        except PVIError as exc:
            if exc.code != "LEASE_LOST":
                with self.store.write() as tx:
                    self.jobs.finish(
                        tx,
                        identity,
                        token,
                        "PARTIAL" if counts["succeeded"] else "FAILED",
                        {"code": exc.code, "message": exc.message},
                    )
        finally:
            resources.close()
