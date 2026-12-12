"""Check for changed collection paths and dispatch opt-in work after import."""

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.execution_recipes import CPU_FALLBACK_MAX_IMAGES
from pvi_core.kernel.types import PVIError
from pvi_core.kernel.types import now as utc_now
from pvi_core.platform.file_safety import has_link
from pvi_core.workflows.collection_automation import options
from pvi_core.workflows.collection_changes import ChangeBatches, pending_changes
from pvi_core.workflows.collection_sync_status import directory_scope, save_sync_status
from services.worker.windows_directory_watch import watch_directory

logger = logging.getLogger(__name__)
POLL_SECONDS = 15
SYNC_TICK = 1
RECONCILE_SECONDS = 120
DEBOUNCE_SECONDS = 0.75
MAX_DEBOUNCE_SECONDS = 3
MAX_PENDING_PATHS = 256


class PendingPaths:
    def __init__(self):
        self._lock = threading.Lock()
        self._paths = set()
        self._version = 0
        self._updated = 0.0
        self._first = 0.0

    def record(self, names):
        with self._lock:
            self._version += 1
            self._updated = time.monotonic()
            if self._paths == set():
                self._first = self._updated
            if names is None:
                self._paths = None
            elif self._paths is not None:
                self._paths.update(names)
                if len(self._paths) > MAX_PENDING_PATHS:
                    self._paths = None

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            if self._paths == set() or (now - self._updated < DEBOUNCE_SECONDS
                                        and now - self._first < MAX_DEBOUNCE_SECONDS):
                return None
            return self._version, None if self._paths is None else tuple(self._paths)

    def observed(self):
        with self._lock:
            if self._paths != set():
                return self._version, None if self._paths is None else tuple(self._paths)
        return None

    def acknowledge(self, version):
        with self._lock:
            if self._version == version:
                self._paths = set()


class DirectoryWatch:
    def __init__(self, root, identity):
        self.identity = identity
        self.pending = PendingPaths()
        self.worklist = None
        self.ready = threading.Event()
        self.stop = threading.Event()

        def notify(names):
            if names == ():
                self.ready.set()
            else:
                self.pending.record(names)

        def run():
            try:
                watch_directory(root, self.stop, notify)
            except OSError:
                if self.ready.is_set():
                    self.pending.record(None)
            finally:
                self.ready.clear()

        self.thread = threading.Thread(target=run, name="collection-directory-watch", daemon=True)
        self.thread.start()


def directory_identity(root):
    try:
        if root.is_dir() and not has_link(root):
            info = root.stat()
            return info.st_dev, info.st_ino
    except OSError:
        return None
    return None


@contextmanager
def watch_collections(c, stopping, epoch, once):
    done = threading.Event()
    natives = {}

    def watch():
        from services.worker.main import BackgroundStop
        deferred, full_due, dirty_due = {}, {}, {}
        identities, checked, reconciling = {}, {}, set()
        published = None
        refresh_at = 0
        libraries = []
        first_tick = True
        try:
            while (first_tick or not done.wait(SYNC_TICK)) and not stopping.is_set():
                first_tick = False
                try:
                    with c.store.read() as tx:
                        if c.jobs.background_paused(tx):
                            continue
                    now = time.monotonic()
                    if now >= refresh_at:
                        if c.store.epoch() != epoch:
                            return
                        with c.store.read() as tx:
                            libraries = [lib for lib in c.assets.libraries(tx) if lib["enabled"]]
                        enabled = {(lib["library_id"], lib["root"]) for lib in libraries}
                        for schedule in (deferred, full_due, dirty_due, identities, checked):
                            for key in schedule.keys() - enabled:
                                del schedule[key]
                        reconciling.intersection_update(enabled)
                        for key in enabled:
                            identity = directory_identity(Path(key[1]))
                            if key not in identities or identities[key] != identity:
                                full_due[key] = now if key in identities else now + POLL_SECONDS
                                reconciling.add(key)
                            identities[key] = identity
                        for key, native in tuple(natives.items()):
                            if key not in enabled or identities[key] != native.identity:
                                native.stop.set()
                                del natives[key]
                        for key in enabled:
                            full_due.setdefault(key, now + POLL_SECONDS)
                        if os.name == "nt":
                            for key in enabled:
                                native = natives.get(key)
                                if native is not None and native.thread.is_alive():
                                    continue
                                identity = identities[key]
                                if identity is not None:
                                    replacement = DirectoryWatch(Path(key[1]), identity)
                                    if native is not None:
                                        replacement.pending.record(None)
                                    natives[key] = replacement
                        refresh_at = now + POLL_SECONDS
                    candidates = []
                    view = {}
                    for library in libraries:
                        key = (library["library_id"], library["root"])
                        native = natives.get(key)
                        pending = native.pending.observed() if native else None
                        if identities.get(key) is None:
                            phase, scope = "OFFLINE", directory_scope(())
                        elif pending is not None:
                            phase, scope = ("PENDING" if pending[1] is not None else "RECONCILING"), directory_scope(pending[1])
                        elif key in reconciling or key not in checked or now >= full_due[key]:
                            phase, scope = "RECONCILING", directory_scope(None)
                        else:
                            phase, scope = "SYNCED", directory_scope(())
                        if key in deferred and phase != "OFFLINE":
                            phase = "RETRYING"
                        view[key[0]] = {"root": key[1], "phase": phase, "last_checked_at": checked.get(key), **scope}
                        if phase == "OFFLINE":
                            continue
                        dirty = native.pending.snapshot() if native and now >= dirty_due.get(key, 0) else None
                        candidates.append((library, key, native, dirty))
                    if view != published:
                        try:
                            save_sync_status(c.settings.data_dir, epoch, view)
                        except OSError as exc:
                            logger.debug("Collection sync status publication delayed (%s)", type(exc).__name__)
                        else:
                            published = view
                    # Drain filesystem changes before starting a routine sweep of another root.
                    for library, key, native, dirty in sorted(candidates, key=lambda item: item[3] is None):
                        if done.is_set() or stopping.is_set():
                            return
                        sweep = BackgroundStop(c, stopping)
                        if sweep.is_set():
                            break
                        start = time.monotonic()
                        if start >= full_due.get(key, 0) and c.store.epoch() != epoch:
                            return
                        if dirty:
                            if directory_identity(Path(key[1])) != native.identity:
                                # Events from a renamed directory handle cannot describe a replacement root.
                                continue
                            if native.worklist is None:
                                native.worklist = (*dirty, ChangeBatches())
                            version, paths, plan = native.worklist
                            try:
                                if pending_changes(c, library, sweep, paths=paths, epoch=epoch, plan=plan):
                                    native.worklist = None
                                    native.pending.acknowledge(version)
                                    if paths is None or key not in reconciling:
                                        checked[key] = utc_now()
                                        reconciling.discard(key)
                                    if paths is None:
                                        full_due[key] = time.monotonic() + RECONCILE_SECONDS
                                deferred.pop(key, None)
                            except (OSError, PVIError) as exc:
                                report_sync_error(key, deferred, exc)
                                dirty_due[key] = time.monotonic() + POLL_SECONDS
                            continue
                        if start < full_due.get(key, 0):
                            continue
                        try:
                            reconciling.add(key)
                            result = pending_changes(c, library, sweep, epoch=epoch)
                            deferred.pop(key, None)
                            if result is True:
                                checked[key] = utc_now()
                                reconciling.discard(key)
                        except (OSError, PVIError) as exc:
                            result = None
                            report_sync_error(key, deferred, exc)
                        if sweep.held:
                            break
                        now = time.monotonic()
                        interval = (
                            RECONCILE_SECONDS
                            if native and native.ready.is_set() and result is not None else POLL_SECONDS
                        )
                        full_due[key] = now + interval + (now - start) * 9
                except PVIError as exc:
                    logger.warning("Collection sync deferred (%s)", exc.code)
        finally:
            for native in natives.values():
                native.stop.set()
            for native in natives.values():
                native.thread.join(timeout=1)

    thread = None
    if not once:
        thread = threading.Thread(target=watch, name="collection-sync", daemon=True)
        thread.start()
    try:
        yield
    finally:
        done.set()
        if thread:
            thread.join(timeout=2)


def report_sync_error(key, deferred, exc):
    code = getattr(exc, "code", type(exc).__name__)
    if deferred.get(key) != code:
        logger.warning("Collection sync deferred for %s (%s)", key[0], code)
        deferred[key] = code


def imported_assets(tx, payload):
    return [dict(row) for row in tx.connection.execute(text("""
        SELECT DISTINCT a.asset_id,a.sha256, s.asset_id IS NOT NULL AS people_done
        FROM job_items i JOIN assets a ON a.asset_id=i.asset_id
        JOIN asset_visibility v ON v.asset_id=a.asset_id
        LEFT JOIN people_scans s ON s.asset_id=a.asset_id
        WHERE i.job_id=:ingest_id AND i.state='SUCCEEDED' AND v.hidden=0 AND a.retired_at IS NULL
          AND EXISTS(SELECT 1 FROM asset_files f WHERE f.asset_id=a.asset_id
                     AND f.library_id=:library_id AND f.status='AVAILABLE')
        ORDER BY a.asset_id
    """), payload).mappings()]


def tag_candidates(c, tx, context, assets, after):
    pending = {a["asset_id"]: a["sha256"] for a in assets if a["asset_id"] > after}
    members = context["members"]
    ready = tx.connection.execute(text("""
        WITH profiles AS (
            SELECT json_extract(value,'$.profile_id') AS profile_id,
                   json_extract(value,'$.fingerprint') AS fingerprint FROM json_each(:members)
        )
        SELECT a.asset_id FROM tag_prediction_assignments a JOIN profiles p USING(profile_id)
        JOIN assets source ON source.asset_id=a.asset_id
        JOIN tag_prediction_artifacts t ON t.prediction_id=a.prediction_id AND t.fingerprint=p.fingerprint
            AND t.asset_sha256=source.sha256
        WHERE a.asset_id IN (SELECT value FROM json_each(:ids)) AND a.state='READY'
        GROUP BY a.asset_id HAVING count(*)=:models
    """), {"members": json.dumps(members), "ids": json.dumps(list(pending)), "models": len(members)}).scalars()
    for asset_id in ready:
        pending.pop(asset_id, None)
    selected = [{"asset_id": asset_id, "sha256": digest} for asset_id, digest in pending.items()]
    blocked = c.ingest_tagging.protection.blocked(tx, selected) if selected else set()
    return [asset for asset in selected if asset["asset_id"] not in blocked]


def run_followup(c, job, stopping):
    payload = job["payload"]
    library_id, identity, token = payload["library_id"], job["job_id"], job["lease_token"]
    counts = dict(job["checkpoint"])
    with c.store.read() as tx:
        policy = options(tx, library_id)
        library = c.assets.library(tx, library_id)
        pool = imported_assets(tx, payload) if library["enabled"] else []
    if stopping.is_set():
        return
    counts["total"] = len(pool)
    context = tag_error = None
    tag_stage = "context"
    candidates = []
    offset = 0
    batch_size = 4096
    source_errors = {}
    admissions = {}
    if pool and policy["auto_tags"] and payload["auto_tags"]:
        try:
            with c.store.read() as tx:
                context = c.ingest_tagging.context(tx, True)
                candidates = tag_candidates(c, tx, context, pool, counts.get("tag_after", payload.get("tag_after", "")))
            if candidates:
                tag_stage = "preflight"
                decisions = c.ingest_tagging.preflight(
                    context, stopping=stopping, source_errors=source_errors, admissions=admissions
                )
                counts["model_preflight"] = decisions
                if any(d["policy"] == "AUTO" and d["selected_device"] == "cpu" for d in decisions):
                    batch_size = CPU_FALLBACK_MAX_IMAGES
        except PVIError as exc:
            context = None
            tag_error = exc
    if source_errors:
        tag_error = next(iter(source_errors.values()))
        counts["model_preflight_errors"] = {
            source: {"code": error.code, **error.details} for source, error in source_errors.items()
        }
        if not admissions:
            context = None
    while not stopping.is_set():
        more = False
        with c.store.write() as tx:
            active = c.jobs.guard(tx, identity, token)
            if active["cancel_requested"]:
                c.jobs.finish(tx, identity, token, "CANCELLED")
                return
            current = options(tx, library_id)
            if not c.assets.library(tx, library_id)["enabled"]:
                c.jobs.finish(tx, identity, token, "CANCELLED")
                return
            if job.get("retry_of") and not current["auto_tags"]:
                c.jobs.finish(tx, identity, token, "CANCELLED")
                return
            if (not job.get("retry_of") and current["auto_people"] and payload["auto_people"]
                    and "people_queued" not in counts):
                assets = [a["asset_id"] for a in pool if not a["people_done"]]
                if assets:
                    c.jobs.submit_people(tx, {"assets": assets, "auto_library_id": library_id})
                counts["people_queued"] = len(assets)
            if current["auto_tags"] and context and offset < len(candidates):
                try:
                    with tx.connection.begin_nested():
                        if not c.ingest_tagging.matches(tx, context, True):
                            raise PVIError("SOURCE_CONTEXT_STALE", "启用的标签模型已变化，请重新扫描。", 409)
                        batch = candidates[offset:offset + batch_size]
                        group = c.source_sets.create_scoped_group(
                            tx, None, context, batch, library_ids=[library_id], followup_admissions=admissions
                        )
                    offset += len(batch)
                    more = offset < len(candidates)
                    if not source_errors:
                        counts["tag_after"] = batch[-1]["asset_id"]
                    if group:
                        counts["tags_queued"] = counts.get("tags_queued", 0) + len(batch)
                except PVIError as exc:
                    tag_error = exc
                    tag_stage = "queue"
            c.jobs.checkpoint(tx, identity, token, counts)
            if not more:
                state = "SUCCEEDED"
                error = None
                if tag_error and current["auto_tags"]:
                    state = "PARTIAL" if counts.get("people_queued") or counts.get("tags_queued") else "FAILED"
                    error = {"code": tag_error.code, "message": tag_error.message, "tag_stage": tag_stage}
                    if tag_stage == "preflight":
                        error.update({key: tag_error.details[key] for key in
                                      ("reason_code", "model_fingerprint", "model_name", "probe_attempts", "probe_ms")
                                      if key in tag_error.details})
                c.jobs.finish(tx, identity, token, state, error)
                return
