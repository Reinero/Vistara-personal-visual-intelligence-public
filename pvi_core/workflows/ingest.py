import hashlib
import json
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from sqlalchemy import text

from pvi_core.assets.digikam import baseline_stamps, initialize_baseline
from pvi_core.assets.public import ImageInfo
from pvi_core.assets.raster import EXTENSIONS
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import path_key
from pvi_core.workflows.collection_automation import finish_catalog
from pvi_core.workflows.collection_changes import collection_path, file_stamp, mark_missing

IMAGE_EXTENSIONS = {"." + extension for extension in EXTENSIONS}
CATALOG_FIRST_BATCH = 4
CATALOG_BATCH_SIZE = 8


@dataclass(frozen=True)
class CatalogItem:
    path: Path
    key: str
    previous: str | None
    state: str
    size_stamp: tuple[int | None, int | None] | None = None
    info: ImageInfo | None = None
    asset_id: str | None = None
    code: str | None = None
    details: dict | None = None


def failure_details(path, root, failed_stamp, exc, assets):
    details = {"path": path.relative_to(root).as_posix(), "size_bytes": failed_stamp[0]}
    if exc.code == "FILE_TOO_LARGE":
        details.update(assets.ingest_source_budget(), **exc.details)
    elif exc.code in {"PIXEL_LIMIT_EXCEEDED", "IMAGE_DECODE_FAILED"}:
        details.update({k: v for k, v in exc.details.items() if k in {
            "width", "height", "source_pixels", "limit_pixels", "limiting_settings",
            "reason", "expected_bytes", "available_bytes",
        }})
    return details


def record_thumbnail(counts, reference, written=False):
    if not reference:
        return {}
    category = ("thumb_digikam" if reference.startswith("digikam-")
                else "thumb_generated" if written else "thumb_cached")
    counts[category] += 1
    return {"thumbnail": category}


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

    def queue(self, tx, library_id, force_verify=False, retry_of=None, *, catalog_only=False, changes=None,
              failure_group=None, digikam_materialize=False):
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
        if digikam_materialize:
            payload["digikam_materialize"] = True
        if retry_of and not catalog_only:
            old = self.jobs.get(tx, retry_of)
            checkpoint = old["checkpoint"]
            catalog_only = "total" in checkpoint and checkpoint.get("processed") == checkpoint["total"]
        if catalog_only:
            payload.update(catalog_only=True, scan_path_keys=True)
            if retry_of:
                parent = self.jobs.get(tx, retry_of)
                if parent["kind"] != "workflows.library_ingest" or parent["library_id"] != library_id:
                    raise PVIError("COLLECTION_SCAN_CHANGED", "入库任务已变化，请刷新。", 409)
                previous = parent["checkpoint"] or {}
                complete = "total" in previous and previous.get("processed", 0) == previous["total"]
                scope = self.jobs.retry_scope(tx, parent)
                if scope is not None:
                    if not scope["keys"]:
                        raise PVIError("COLLECTION_SCAN_CHANGED", "当前没有可重试的文件。", 409)
                    payload["retry_keys"] = scope["keys"]
                if failure_group:
                    if not complete:
                        raise PVIError("COLLECTION_SCAN_INCOMPLETE", "请先继续未完成的入库，再按失败分组重试。", 409)
                    if not set(self.jobs.failed_scan_keys(tx, retry_of, failure_group, retry_of)).intersection(payload.get("retry_keys", [])):
                        raise PVIError("COLLECTION_SCAN_CHANGED", "此分组已没有可重试的文件。", 409)
                    payload["failure_group"] = failure_group
                payload.update(
                    scan_path_keys=parent["payload"].get("scan_path_keys", False),
                    retry_only_failed=complete,
                    retry_compaction=not failure_group and previous.get("stage") == "COMPACT_THUMBNAILS",
                    **({"digikam_materialize": True} if parent["payload"].get("digikam_materialize") else {}),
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

    def finish_import(self, tx, job, counts, final):
        candidates = counts.get("thumbnail_candidates")
        if (job["payload"].get("catalog_only") and counts.get("succeeded") and candidates != 0
                and final in {"SUCCEEDED", "PARTIAL"}):
            options = {"ingest_id": job["job_id"]}
            if candidates is not None:
                options["candidate_receipts"] = True
            if job["retry_of"] and not job["payload"].get("retry_compaction"):
                options["retry_parent"] = job["retry_of"]
            background = self.jobs.submit_thumbnail_compaction(tx, options)
            counts["thumbnail_job_id"] = background["job_id"]
        counts["stage"] = "COMPLETE"
        self.jobs.checkpoint(tx, job["job_id"], job["lease_token"], counts)
        finish_catalog(self.jobs, tx, job, final, counts)
        if job["payload"].get("digikam_materialize") and final in {"SUCCEEDED", "PARTIAL"} and counts.get("succeeded"):
            from pvi_core.workflows.digikam_import import refresh_bound

            refresh_bound(self.jobs, tx, job["library_id"])

    def stage_catalog_item(self, job, path, prepared, observed, key, previous, root, *,
                           initial, catalog_mode, changes, retry_only_failed):
        library_id, identity = job["library_id"], job["job_id"]
        if previous in {"SUCCEEDED", "SKIPPED"}:
            if changes is None and not retry_only_failed and previous == "SUCCEEDED":
                return CatalogItem(path, key, previous, "SEEN")
            return None

        stamp = file_stamp(path) if changes is not None else observed
        if path.suffix.lower() not in IMAGE_EXTENSIONS or (
            changes is not None and not retry_only_failed
            and list(stamp) != changes["upsert"][path.relative_to(root).as_posix()]
        ):
            return CatalogItem(path, key, previous, "SKIPPED",
                               code="FILE_CHANGED" if changes is not None else "UNSUPPORTED_FORMAT")
        try:
            if not initial and (catalog_mode or not job["payload"].get("force_verify")):
                if stamp is None:
                    stamp = file_stamp(path)
                reuse = self.assets.repository.reuse if catalog_mode or changes is not None else self.assets.reuse
                with self.store.read() as tx:
                    asset_id = reuse(tx, library_id, path, identity, stamp=stamp, mark_seen=False)
                if asset_id:
                    return CatalogItem(path, key, previous, "SUCCEEDED", size_stamp=stamp if observed is None else None,
                                       asset_id=asset_id)
            info = prepared.result() if prepared is not None else self.assets.inspect(
                path, root, warm_display=False, defer_thumbnail=True
            )
            return CatalogItem(path, key, previous, "SUCCEEDED", size_stamp=(info.size, info.mtime_ns), info=info)
        except PVIError as exc:
            if exc.code == "LEASE_LOST":
                raise
            failed_stamp = stamp if stamp is not None else file_stamp(path)
            details = failure_details(path, root, failed_stamp, exc, self.assets)
            return CatalogItem(path, key, previous, "FAILED", size_stamp=failed_stamp, code=exc.code, details=details)

    def commit_catalog_batch(self, job, items, counts, stopping, root, *, catalog_mode):
        identity, token, library_id = job["job_id"], job["lease_token"], job["library_id"]
        next_counts = counts.copy()
        mapping = {"SUCCEEDED": "succeeded", "FAILED": "failed", "SKIPPED": "skipped"}
        with self.store.write() as tx:
            running = self.jobs.guard(tx, identity, token)
            if running["cancel_requested"]:
                self.jobs.finish(tx, identity, token, "CANCELLED")
                return False
            if stopping.is_set():
                return False
            reused_ids = [item.asset_id for item in items if item.asset_id and item.state == "SUCCEEDED"]
            references = dict(tx.connection.execute(text(
                "SELECT asset_id,thumbnail_ref FROM assets WHERE asset_id IN (SELECT value FROM json_each(:ids))"
            ), {"ids": json.dumps(reused_ids)}).tuples().all()) if reused_ids else {}
            for item in items:
                if item.state == "SEEN":
                    self.assets.seen(tx, library_id, item.path, token)
                    continue
                state, code, details, asset_id = item.state, item.code, item.details, item.asset_id
                stamp = item.size_stamp
                if state == "SUCCEEDED":
                    current = file_stamp(item.path) if stamp is not None else None
                    if current != stamp:
                        state, code, asset_id = "FAILED", "CHANGED_DURING_READ", None
                        details = {"path": item.path.relative_to(root).as_posix(), "size_bytes": current[0]}
                        stamp = current
                    elif item.info is not None:
                        ref = item.info.thumbnail_ref
                        if "thumbnail_candidates" in next_counts and ref.startswith("thumb-v1-") and ref.endswith(".png"):
                            previous_ref = tx.connection.execute(text(
                                "SELECT thumbnail_ref FROM assets WHERE sha256=:sha AND retired_at IS NULL"
                            ), {"sha": item.info.sha256}).scalar()
                            if item.info.thumbnail_written or previous_ref != ref:
                                next_counts["thumbnail_candidates"] += 1
                                details = {"thumbnail_candidate": True}
                        details = (details or {}) | record_thumbnail(next_counts, ref, item.info.thumbnail_written)
                        asset_id = self.assets.record(tx, library_id, item.path, item.info, token)
                        if catalog_mode:
                            tx.connection.execute(text(
                                "DELETE FROM digikam_catalog_files WHERE library_id=:lib AND path=:path"
                            ), {"lib": library_id, "path": path_key(item.path)})
                    else:
                        details = record_thumbnail(next_counts, references.get(asset_id))
                        self.assets.seen(tx, library_id, item.path, token)
                if state == "FAILED":
                    self.assets.failed_file(tx, library_id, item.path, code, token, stamp=stamp)
                self.jobs.item(tx, identity, token, item.key, state, code, asset_id, details=details)
                if "retry_attempted" in next_counts:
                    next_counts["retry_attempted"] += 1
                if item.previous in mapping:
                    next_counts[mapping[item.previous]] -= 1
                else:
                    next_counts["processed"] += 1
                next_counts[mapping[state]] += 1
            self.jobs.checkpoint(tx, identity, token, next_counts)
        counts.update(next_counts)
        return True

    def run_catalog_batches(self, job, worklist, key_for, counts, stopping, root, *,
                            initial, catalog_mode, changes, retry_only_failed):
        identity, token = job["job_id"], job["lease_token"]
        items = []
        limit = CATALOG_BATCH_SIZE if counts["processed"] else CATALOG_FIRST_BATCH
        for path, prepared, observed in worklist:
            if stopping.is_set():
                return False
            key = key_for(path)
            with self.store.read() as tx:
                cancelled = self.jobs.guard(tx, identity, token)["cancel_requested"]
                previous = self.jobs.item_state(tx, identity, key)
            if cancelled:
                with self.store.write() as tx:
                    self.jobs.finish(tx, identity, token, "CANCELLED")
                return False
            staged = self.stage_catalog_item(
                job, path, prepared, observed, key, previous, root, initial=initial,
                catalog_mode=catalog_mode, changes=changes, retry_only_failed=retry_only_failed,
            )
            if staged is not None:
                items.append(staged)
            if len(items) >= limit:
                if not self.commit_catalog_batch(job, items, counts, stopping, root, catalog_mode=catalog_mode):
                    return False
                items.clear()
                limit = CATALOG_BATCH_SIZE
        if items:
            return self.commit_catalog_batch(job, items, counts, stopping, root, catalog_mode=catalog_mode)
        return not stopping.is_set()

    def run_legacy_items(self, job, paths, key_for, counts, stopping, root, changes):
        identity, token = job["job_id"], job["lease_token"]
        for path in paths:
            key = key_for(path)
            with self.store.read() as tx:
                state = self.jobs.guard(tx, identity, token)
                old_state = self.jobs.item_state(tx, identity, key)
                # A resumed legacy scan replaces the existing receipt. Its
                # thumbnail must also be counted once, even on a cache hit.
                if old_state == "SUCCEEDED":
                    prior = tx.connection.exec_driver_sql(
                        "SELECT json_extract(details_json,'$.thumbnail') FROM job_items "
                        "WHERE job_id=? AND item_key=?", (identity, key)
                    ).scalar()
                    if prior in ("thumb_digikam", "thumb_cached", "thumb_generated") and counts[prior]:
                        counts[prior] -= 1
            if state["cancel_requested"]:
                with self.store.write() as tx:
                    self.jobs.finish(tx, identity, token, "CANCELLED")
                return False
            if stopping.is_set():
                return False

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
                changes is not None and
                list(stamp) != changes["upsert"][path.relative_to(root).as_posix()]
            ):
                count_result("SKIPPED")
                with self.store.write() as tx:
                    self.jobs.item(tx, identity, token, key, "SKIPPED",
                                   "FILE_CHANGED" if changes is not None else "UNSUPPORTED_FORMAT")
                    self.jobs.checkpoint(tx, identity, token, counts)
                continue
            try:
                if not job["payload"].get("force_verify") or job["retry_of"]:
                    with self.store.write() as tx:
                        self.jobs.guard(tx, identity, token)
                        if changes is not None:
                            reused = self.assets.repository.reuse(tx, job["library_id"], path, token, stamp=stamp)
                        else:
                            reused = self.assets.reuse(tx, job["library_id"], path, token)
                        if reused:
                            ref = tx.connection.execute(text("SELECT thumbnail_ref FROM assets WHERE asset_id=:id"), {"id": reused}).scalar()
                            self.jobs.item(tx, identity, token, key, "SUCCEEDED", asset_id=reused,
                                           details=record_thumbnail(counts, ref))
                            count_result("SUCCEEDED")
                            self.jobs.checkpoint(tx, identity, token, counts)
                    if reused:
                        continue
                info = self.assets.inspect(path, root)
                with self.store.write() as tx:
                    self.jobs.guard(tx, identity, token)
                    asset_id = self.assets.record(tx, job["library_id"], path, info, token)
                    self.jobs.item(tx, identity, token, key, "SUCCEEDED", asset_id=asset_id,
                                   details=record_thumbnail(counts, info.thumbnail_ref, info.thumbnail_written))
                    count_result("SUCCEEDED")
                    self.jobs.checkpoint(tx, identity, token, counts)
            except PVIError as exc:
                if exc.code == "LEASE_LOST":
                    raise
                count_result("FAILED")
                failed_stamp = stamp if stamp is not None else file_stamp(path)
                with self.store.write() as tx:
                    self.jobs.guard(tx, identity, token)
                    self.assets.failed_file(tx, job["library_id"], path, exc.code, token,
                                            stamp=failed_stamp)
                    self.jobs.item(tx, identity, token, key, "FAILED", exc.code,
                                   details=failure_details(path, root, failed_stamp, exc, self.assets))
                    self.jobs.checkpoint(tx, identity, token, counts)
        return True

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
        for category in ("thumb_digikam", "thumb_cached", "thumb_generated"):
            counts.setdefault(category, 0)
        if catalog_only and not job["retry_of"] and not counts["processed"] and "stage" not in counts:
            counts.setdefault("thumbnail_candidates", 0)
        retry_only_failed = catalog_only and job["payload"].get("retry_only_failed", False)
        path_keys = catalog_only and job["payload"].get("scan_path_keys", False)

        def key_for(path):
            if path_keys:
                return "SCANPATH:" + path.relative_to(root).as_posix()
            return "SCAN:" + hashlib.sha256(str(path).encode()).hexdigest()
        resources = ExitStack()
        try:
            if counts.get("stage") == "COMPACT_THUMBNAILS":
                # An older worker may have stopped after it committed every original.
                with self.store.write() as tx:
                    active = self.jobs.guard(tx, identity, token)
                    final = "CANCELLED" if active["cancel_requested"] else counts["scan_outcome"]
                    self.finish_import(tx, job, counts, final)
                return
            if not library["enabled"]:
                raise PVIError("LIBRARY_DISABLED", "Library is disabled", 409)
            baseline = {}
            catalog_mode = False
            scoped_paths = None
            if changes is not None and not retry_only_failed:
                self.assets.validate_root(str(root))
                scoped_paths = tuple(collection_path(root, name) for name in changes["upsert"])
            if catalog_only:
                initialize_baseline(self.store, self.assets, self.jobs, library, job, stopping)
                with self.store.read() as tx:
                    catalog_mode = tx.connection.execute(text(
                        "SELECT 1 FROM digikam_collections WHERE library_id=:lib"
                    ), {"lib": job["library_id"]}).scalar() is not None
                    if catalog_mode and not retry_only_failed and not job["payload"].get("digikam_materialize"):
                        baseline = baseline_stamps(tx, job["library_id"], paths=scoped_paths)
            if scoped_paths is not None:
                paths = ((path, None) for path in scoped_paths) if catalog_only else iter(scoped_paths)
            elif retry_only_failed:
                with self.store.read() as tx:
                    failed_keys = self.jobs.failed_scan_keys(
                        tx, identity, job["payload"].get("failure_group"), job["retry_of"]
                    )
                    if "retry_keys" in job["payload"]:
                        parent = self.jobs.get(tx, job["retry_of"])
                        current_scope = self.jobs.retry_scope(tx, parent)
                        allowed = set(job["payload"]["retry_keys"]).intersection(current_scope["keys"])
                        failed_keys = [key for key in failed_keys if key in allowed]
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
            elif catalog_mode:
                paths = self.assets.walk(root, with_stat=True)
            elif catalog_only:
                paths = ((path, None) for path in self.assets.walk(root))
            else:
                paths = self.assets.walk(root)
            if catalog_only and not retry_only_failed:
                # Keep discovery order and preflight error semantics while spilling
                # the exact worklist to disk. A restarted lease rediscovers safely.
                manifest = resources.enter_context(
                    tempfile.TemporaryFile(mode="w+t", encoding="utf-8", dir=self.store.path.parent)
                )
                total = 0
                reused_catalog = 0
                for discovered, (path, info) in enumerate(paths, start=1):
                    if stopping.is_set():
                        return
                    if discovered % 128 == 1:
                        with self.store.read() as tx:
                            cancelled = self.jobs.guard(tx, identity, token)["cancel_requested"]
                        if cancelled:
                            with self.store.write() as tx:
                                self.jobs.finish(tx, identity, token, "CANCELLED")
                            return
                    expected_stamp = baseline.get(path_key(path)) if baseline else None
                    if expected_stamp is not None:
                        if info is not None:
                            unchanged = (info.st_size, info.st_mtime_ns) == expected_stamp
                        else:
                            planned = changes["upsert"][path.relative_to(root).as_posix()]
                            unchanged = list(expected_stamp) == planned and file_stamp(path) == expected_stamp
                        if unchanged:
                            reused_catalog += 1
                            continue
                    total += 1
                    observed = (info.st_size, info.st_mtime_ns) if info is not None else None
                    manifest.write(json.dumps([str(path), observed], ensure_ascii=False) + "\n")
                manifest.seek(0)
                entries = (
                    (Path(path), tuple(stamp) if stamp is not None else None)
                    for path, stamp in map(json.loads, manifest)
                )
                counts["total"] = total
                if catalog_mode:
                    counts["digikam_reused"] = reused_catalog
                with self.store.write() as tx:
                    self.jobs.checkpoint(tx, identity, token, counts)
            if initial and not catalog_mode:
                executor = ThreadPoolExecutor(max_workers=6)
                resources.callback(executor.shutdown, cancel_futures=True)
                prepared = inspect_window((path for path, _ in entries), executor, self.assets.inspect, root)
                worklist = ((path, future, None) for path, future in prepared)
            if catalog_only:
                if retry_only_failed:
                    worklist = ((path, None, None) for path in paths)
                elif not initial or catalog_mode:
                    worklist = ((path, None, stamp) for path, stamp in entries)
                if not self.run_catalog_batches(
                    job, worklist, key_for, counts, stopping, root, initial=initial,
                    catalog_mode=catalog_mode, changes=changes, retry_only_failed=retry_only_failed,
                ):
                    return
            elif not self.run_legacy_items(job, paths, key_for, counts, stopping, root, changes):
                return
            with self.store.write() as tx:
                state = self.jobs.guard(tx, identity, token)
                if state["cancel_requested"]:
                    self.jobs.finish(tx, identity, token, "CANCELLED")
                    return
                if stopping.is_set():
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
                if catalog_only:
                    self.finish_import(tx, job, counts, final)
                elif not self.indexing or not job["payload"].get("plan_visual"):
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
