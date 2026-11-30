"""Check for changed collection paths and dispatch opt-in work after import."""

import json
import logging
import threading
import time
from contextlib import contextmanager

from sqlalchemy import text

from pvi_core.kernel.execution_recipes import CPU_FALLBACK_MAX_IMAGES
from pvi_core.kernel.types import PVIError
from pvi_core.workflows.collection_automation import options
from pvi_core.workflows.collection_changes import pending_changes

logger = logging.getLogger(__name__)
POLL_SECONDS = 15


@contextmanager
def watch_collections(c, stopping, epoch, once):
    done = threading.Event()

    def watch():
        deferred = {}
        due = {}
        while not done.wait(POLL_SECONDS) and not stopping.is_set():
            try:
                if c.store.epoch() != epoch:
                    return
                with c.store.read() as tx:
                    libraries = c.assets.libraries(tx)
                for library in libraries:
                    if done.is_set() or stopping.is_set():
                        return
                    identity = library["library_id"]
                    start = time.monotonic()
                    if not library["enabled"] or start < due.get(identity, 0):
                        continue
                    try:
                        pending_changes(c, library, stopping)
                        deferred.pop(identity, None)
                    except (OSError, PVIError) as exc:
                        code = getattr(exc, "code", type(exc).__name__)
                        if deferred.get(identity) != code:
                            logger.warning("Collection sync deferred for %s (%s)", identity, code)
                            deferred[identity] = code
                    finally:
                        now = time.monotonic()
                        due[identity] = now + (now - start) * 9
            except PVIError as exc:
                logger.warning("Collection sync deferred (%s)", exc.code)
    thread = None
    if not once:
        thread = threading.Thread(target=watch, name="collection-sync", daemon=True)
        thread.start()
    try:
        yield
    finally:
        done.set()
        if thread:
            thread.join(timeout=1)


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
        JOIN tag_prediction_artifacts t ON t.prediction_id=a.prediction_id AND t.fingerprint=p.fingerprint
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
    candidates = []
    offset = 0
    batch_size = 4096
    if pool and policy["auto_tags"] and payload["auto_tags"]:
        try:
            with c.store.read() as tx:
                context = c.ingest_tagging.context(tx, True)
                candidates = tag_candidates(c, tx, context, pool, counts.get("tag_after", ""))
            if candidates:
                decisions = c.ingest_tagging.preflight(context, stopping=stopping)
                if any(d["policy"] == "AUTO" and d["selected_device"] == "cpu" for d in decisions):
                    batch_size = CPU_FALLBACK_MAX_IMAGES
        except PVIError as exc:
            context = None
            tag_error = exc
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
            if current["auto_people"] and payload["auto_people"] and "people_queued" not in counts:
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
                        c.source_sets.create_scoped_group(tx, None, context, batch, library_ids=[library_id])
                    offset += len(batch)
                    more = offset < len(candidates)
                    counts["tag_after"] = batch[-1]["asset_id"]
                    counts["tags_queued"] = counts.get("tags_queued", 0) + len(batch)
                except PVIError as exc:
                    tag_error = exc
            c.jobs.checkpoint(tx, identity, token, counts)
            if not more:
                state = "SUCCEEDED"
                error = None
                if tag_error and current["auto_tags"]:
                    state = "PARTIAL" if counts.get("people_queued") or counts.get("tags_queued") else "FAILED"
                    error = {"code": tag_error.code, "message": tag_error.message}
                c.jobs.finish(tx, identity, token, state, error)
                return
