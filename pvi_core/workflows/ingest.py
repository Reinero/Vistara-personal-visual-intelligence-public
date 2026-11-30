import hashlib
import json
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import islice
from pathlib import Path

from sqlalchemy import text

from pvi_core.assets.raster import EXTENSIONS
from pvi_core.kernel.types import PVIError
from pvi_core.workflows.collection_automation import finish_catalog
from pvi_core.workflows.collection_changes import collection_path, file_stamp, mark_missing

IMAGE_EXTENSIONS = {"." + extension for extension in EXTENSIONS}


def inspect_window(paths, executor, inspect, root):
    def submit(path):
        if path.suffix.lower() in IMAGE_EXTENSIONS:
            return executor.submit(inspect, path, root, warm_display=False, defer_thumbnail=True)
        return None

    pending = deque((path, submit(path)) for path in islice(paths, 6))
    while pending:
        path, work = pending.popleft()
        yield path, work
        following = next(paths, None)
        if following is not None:
            pending.append((following, submit(following)))


class LibraryWorkflows:
    def __init__(self, store, assets, jobs, indexing=None):
        self.store, self.assets, self.jobs = store, assets, jobs
        self.indexing = indexing

    def queue(self, tx, library_id, force_verify=False, retry_of=None, *, catalog_only=False, changes=None):
        library = self.assets.library(tx, library_id)
        if not library["enabled"]:
            raise PVIError("LIBRARY_DISABLED", "Enable the library before scanning", 409)
        payload = {
            "library_id": library_id,
            "force_verify": force_verify,
            "payload_version": 1,
            "plan_visual": self.indexing is not None and not catalog_only,
        }
        parent = None
        if changes is not None:
            payload["changes"] = changes
        if catalog_only:
            payload.update(catalog_only=True, scan_path_keys=True)
            if retry_of:
                parent = self.jobs.get(tx, retry_of)
                if parent["kind"] != "workflows.library_ingest" or parent["library_id"] != library_id:
                    raise PVIError("COLLECTION_SCAN_CHANGED", "入库任务已变化，请刷新。", 409)
                previous = parent["checkpoint"] or {}
                complete = "total" in previous and previous.get("processed", 0) == previous["total"]
                payload.update(
                    scan_path_keys=parent["payload"].get("scan_path_keys", False),
                    retry_only_failed=complete,
                    retry_compaction=previous.get("stage") == "COMPACT_THUMBNAILS",
                    **({"changes": parent["payload"]["changes"]} if "changes" in parent["payload"] else {}),
                )
        job = self.jobs.submit(tx, library_id, payload, retry_of)
        if parent and job["retry_of"] == retry_of and not job["checkpoint"]:
            self.jobs.inherit_scan_items(tx, parent, job["job_id"])
            job = self.jobs.get(tx, job["job_id"])
        return job

    def set_enabled(self, tx, library_id, enabled, revision):
        busy = self.jobs.busy(tx, library_id)
        if busy:
            raise PVIError("LIBRARY_BUSY", "Wait for or cancel the active scan", 409, job_id=busy)
        library = self.assets.library(tx, library_id)
        if enabled and not library["retired_at"]:
            self.assets.validate_root(library["root"])
        return self.assets.set_enabled(tx, library_id, enabled, revision)

    def compact_import_thumbnails(self, job, counts, stopping):
        from pvi_core.platform.public import compact_ingest_thumbnails

        identity, token = job["job_id"], job["lease_token"]

        def keep_going():
            if stopping.is_set():
                return False
            with self.store.write() as tx:
                if self.jobs.guard(tx, identity, token)["cancel_requested"]:
                    return False
                self.jobs.checkpoint(tx, identity, token, counts)
            return True

        options = {"job_id": identity, "keep_going": keep_going}
        if job["retry_of"] and not job["payload"].get("retry_compaction"):
            options["retry_parent"] = job["retry_of"]
        result = compact_ingest_thumbnails(self.store, self.store.path.parent.parent, **options)
        if stopping.is_set():
            return
        with self.store.write() as tx:
            cancelled = self.jobs.guard(tx, identity, token)["cancel_requested"]
            counts["thumbnails_compacted"] = counts.get("thumbnails_compacted", 0) + result["converted"]
            counts["thumbnail_cleanup_pending"] = result["cleanup_pending"]
            counts["stage"] = "COMPLETE"
            self.jobs.checkpoint(tx, identity, token, counts)
            finish_catalog(self.jobs, tx, job, "CANCELLED" if cancelled else counts["scan_outcome"], counts)

    def run(self, job, stopping):
        identity, token = job["job_id"], job["lease_token"]
        with self.store.read() as tx:
            library = self.assets.library(tx, job["library_id"])
            catalog_only = job["payload"].get("catalog_only", False)
            changes = job["payload"].get("changes")
            initial = catalog_only and not job["retry_of"] and changes is None and not tx.connection.execute(
                text("SELECT EXISTS(SELECT 1 FROM asset_files WHERE library_id=:library)"),
                {"library": job["library_id"]},
            ).scalar_one()
        root = Path(library["root"])
        counts = dict(job["checkpoint"] or {"processed": 0, "succeeded": 0, "failed": 0, "skipped": 0})
        retry_only_failed = catalog_only and job["payload"].get("retry_only_failed", False)
        path_keys = catalog_only and job["payload"].get("scan_path_keys", False)

        def key_for(path):
            if path_keys:
                return "SCANPATH:" + path.relative_to(root).as_posix()
            return "SCAN:" + hashlib.sha256(str(path).encode()).hexdigest()
        resources = ExitStack()
        try:
            if counts.get("stage") == "COMPACT_THUMBNAILS":
                self.compact_import_thumbnails(job, counts, stopping)
                return
            if not library["enabled"]:
                raise PVIError("LIBRARY_DISABLED", "Library is disabled", 409)
            if changes is not None and not retry_only_failed:
                self.assets.validate_root(str(root))
                paths = (collection_path(root, name) for name in changes["upsert"])
            elif retry_only_failed:
                with self.store.read() as tx:
                    failed_keys = self.jobs.failed_scan_keys(tx, identity)
                if path_keys:
                    def recorded_paths():
                        for key in failed_keys:
                            path = Path(key.removeprefix("SCANPATH:"))
                            if (not key.startswith("SCANPATH:") or not path.parts or path.anchor
                                    or ".." in path.parts):
                                raise PVIError("INVALID_SCAN_PATH", "入库检查点路径异常。", 409)
                            yield root / path

                    paths = recorded_paths()
                elif failed_keys:
                    # Old receipts contain only path hashes. Resolve them by walking names,
                    # without opening any successful or skipped original.
                    failures = set(failed_keys)
                    paths = (path for path in self.assets.walk(root) if key_for(path) in failures)
                else:
                    paths = ()
            else:
                paths = self.assets.walk(root)
            if catalog_only and not retry_only_failed:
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
            if initial:
                executor = ThreadPoolExecutor(max_workers=6)
                resources.callback(executor.shutdown, cancel_futures=True)
                worklist = inspect_window(paths, executor, self.assets.inspect, root)
            else:
                worklist = ((path, None) for path in paths)
            for path, prepared in worklist:
                key = key_for(path)
                with self.store.read() as tx:
                    state = self.jobs.guard(tx, identity, token)
                    old_state = self.jobs.item_state(tx, identity, key)
                if stopping.is_set() or state["cancel_requested"]:
                    with self.store.write() as tx:
                        self.jobs.finish(tx, identity, token, "CANCELLED")
                    return

                if catalog_only and old_state in {"SUCCEEDED", "SKIPPED"}:
                    if changes is None and not retry_only_failed and old_state == "SUCCEEDED":
                        with self.store.write() as tx:
                            self.jobs.guard(tx, identity, token)
                            self.assets.seen(tx, job["library_id"], path, token)
                    continue

                def count_result(new_state):
                    if "retry_attempted" in counts:
                        counts["retry_attempted"] += 1
                    mapping = {"SUCCEEDED": "succeeded", "FAILED": "failed", "SKIPPED": "skipped"}
                    if old_state in mapping:
                        counts[mapping[old_state]] -= 1
                    else:
                        counts["processed"] += 1
                    counts[mapping[new_state]] += 1

                stamp = file_stamp(path) if changes is not None else None
                if path.suffix.lower() not in IMAGE_EXTENSIONS or (
                    changes is not None and not retry_only_failed and
                    list(stamp) != changes["upsert"][path.relative_to(root).as_posix()]
                ):
                    count_result("SKIPPED")
                    with self.store.write() as tx:
                        self.jobs.item(tx, identity, token, key, "SKIPPED",
                                       "FILE_CHANGED" if changes is not None else "UNSUPPORTED_FORMAT")
                        self.jobs.checkpoint(tx, identity, token, counts)
                    continue
                try:
                    if not initial and (not job["payload"].get("force_verify") or (
                        job["retry_of"] and not catalog_only
                    )):
                        with self.store.write() as tx:
                            self.jobs.guard(tx, identity, token)
                            reused = self.assets.reuse(tx, job["library_id"], path, token)
                            if reused:
                                self.jobs.item(tx, identity, token, key, "SUCCEEDED", asset_id=reused)
                                count_result("SUCCEEDED")
                                self.jobs.checkpoint(tx, identity, token, counts)
                        if reused:
                            continue
                    if prepared is not None:
                        info = prepared.result()
                    elif catalog_only:
                        info = self.assets.inspect(path, root, warm_display=False, defer_thumbnail=True)
                    else:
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
                        self.assets.failed_file(tx, job["library_id"], path, exc.code, token,
                                                stamp=stamp if stamp is not None else file_stamp(path))
                        self.jobs.item(tx, identity, token, key, "FAILED", exc.code)
                        self.jobs.checkpoint(tx, identity, token, counts)
            with self.store.write() as tx:
                state = self.jobs.guard(tx, identity, token)
                if state["cancel_requested"] or stopping.is_set():
                    self.jobs.finish(tx, identity, token, "CANCELLED")
                    return
                if not retry_only_failed:
                    if changes is None:
                        self.assets.finish_scan(tx, job["library_id"], token)
                    else:
                        counts["missing"] = mark_missing(
                            self.assets, self.store, tx, job["library_id"], root, changes["missing"]
                        )
                        self.jobs.checkpoint(tx, identity, token, counts)
                final = (
                    "PARTIAL"
                    if counts["failed"] and counts["succeeded"]
                    else "FAILED"
                    if counts["failed"]
                    else "SUCCEEDED"
                )
                if catalog_only and counts["succeeded"]:
                    counts.update(stage="COMPACT_THUMBNAILS", scan_outcome=final)
                    self.jobs.checkpoint(tx, identity, token, counts)
                elif not self.indexing or not job["payload"].get("plan_visual"):
                    self.jobs.finish(tx, identity, token, final)
            if catalog_only and counts["succeeded"]:
                self.compact_import_thumbnails(job, counts, stopping)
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
