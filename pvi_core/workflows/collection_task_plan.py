"""Internal, page-at-a-time preview of registered collection assets. No dispatch."""

import hashlib
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from time import perf_counter as monotonic

from sqlalchemy.exc import DBAPIError

from pvi_core.kernel import pixai_compat
from pvi_core.kernel.tag_types import checked
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link
from pvi_core.vision.prediction_storage import (
    DIGEST,
    PACK_REF,
    PredictionPackReaders,
    decompress_prediction_frame,
)
from pvi_core.vision.tagging import TaggerRegistry
from pvi_core.workflows.cancelled_tag_runs import cancelled_owners
from pvi_core.workflows.tag_publication_pending import matches_pointer, read_pending

_PAGE_ROWS = """
SELECT f.asset_id,a.sha256,count(*) paths,max(f.status='AVAILABLE') available,
       v.hidden,s.job_id face_job
FROM asset_files f INDEXED BY asset_files_asset JOIN assets a USING(asset_id)
LEFT JOIN asset_visibility v USING(asset_id) LEFT JOIN people_scans s USING(asset_id)
WHERE f.library_id=? AND f.asset_id>? AND a.retired_at IS NULL
"""
_PAGE_ORDER = " GROUP BY f.asset_id ORDER BY f.asset_id LIMIT ?"
PAGE = _PAGE_ROWS + _PAGE_ORDER
_PENDING_FILTER = """
AND f.asset_id<=? AND f.asset_id IN (
    SELECT asset_id FROM tag_prediction_assignments
    WHERE profile_id IN (SELECT value FROM json_each(?))
      AND state='PENDING' AND prediction_id IS NULL AND asset_id>? AND asset_id<=?
)
"""
PENDING_PAGE = _PAGE_ROWS + _PENDING_FILTER + _PAGE_ORDER
PAIRS = """
WITH ids AS MATERIALIZED (SELECT value aid FROM json_each(?)),
page_artifacts AS MATERIALIZED (
    SELECT asset_id,prediction_id,asset_sha256,checksum,execution_recipe_id,output_ref,label_manifest_hash
    FROM tag_prediction_artifacts
    WHERE fingerprint=? AND asset_id IN (SELECT aid FROM ids)
)
SELECT i.aid,x.state,x.prediction_id assigned,t.prediction_id,t.asset_sha256,t.checksum,
       t.execution_recipe_id,t.output_ref,t.label_manifest_hash,
       EXISTS(SELECT 1 FROM app_state WHERE name='tag-cleanup:'||i.aid) cleaned
FROM ids i LEFT JOIN tag_prediction_assignments x ON x.asset_id=i.aid AND x.profile_id=?
LEFT JOIN page_artifacts t ON t.asset_id=i.aid
ORDER BY i.aid, (t.prediction_id=x.prediction_id) DESC,t.prediction_id LIMIT ?
"""

# Drive the join from jobs_queue even when historical runs contain large manifests.
ACTIVE_RUNS = """
SELECT CASE WHEN length(CAST(manifest_json AS blob))<=131072 THEN manifest_json END manifest_json,
       checksum FROM jobs CROSS JOIN tag_prediction_runs USING(job_id)
WHERE profile_id=? AND state IN ('QUEUED','RUNNING') LIMIT 5
"""


NEXT_STEP = {
    "READY": "SKIP_COMPUTE",
    "REUSABLE": "VERIFY_AND_LINK",
    "MISSING": "EXECUTION_PREFLIGHT",
    "EXCLUDED": "BLOCK",
    "IN_FLIGHT": "WAIT_FOR_RUN",
    "ELIGIBILITY_UNKNOWN": "BLOCK",
    "ARTIFACT_INVALID": "REPAIR_ARTIFACT",
    "RECIPE_UNKNOWN": "RESOLVE_RECIPE",
    "IDENTITY_OR_CLEANUP": "RECHECK_IDENTITY",
    "ARTIFACT_UNAVAILABLE": "RESTORE_ACCESS",
    "FORMAT_NOT_VERIFIED": "VERIFY_WITH_OWNER",
    "PENDING_OWNERSHIP_UNKNOWN": "VERIFY_WITH_OWNER",
    "PERMANENT_ITEM_FAILURE": "REPAIR_INPUT",
}

MAX_PREVIEW_DECODED_BYTES = 2 * 1024 * 1024


def _verify(root, row, manifest, fp, usage, end, count, byte_limit):
    digest = row["checksum"]
    base = f"tag-predictions/{digest}.json"
    ref = row["output_ref"]
    packed = PACK_REF.fullmatch(ref)
    if not DIGEST.fullmatch(digest) or (not packed and ref not in (base, base + ".zst")):
        return "FORMAT_NOT_VERIFIED"
    if usage["artifacts"] >= count or monotonic() >= end:
        return "VERIFY_BUDGET"
    usage["artifacts"] += 1
    remaining = byte_limit - usage["bytes"]

    def admit(size, decoded):
        if monotonic() >= end:
            raise TimeoutError
        if size > remaining or decoded > MAX_PREVIEW_DECODED_BYTES:
            raise OverflowError

    def consumed(size):
        usage["bytes"] += size

    try:
        if packed:
            with closing(PredictionPackReaders(root)) as packs:
                data = packs.read(ref, digest, admit=admit, consumed=consumed)
        else:
            path = root / ref
            if has_link(path):
                return "ARTIFACT_UNAVAILABLE"
            with path.open("rb") as stream:
                size = stream.seek(0, 2)
                admit(size + 1, size)
                stream.seek(0)
                data = stream.read(size + 1)
                consumed(len(data))
            if len(data) != size:
                return "ARTIFACT_CHANGED"
            if ref.endswith(".zst"):
                raw_size = int.from_bytes(data[:4], "big")
                if not 0 < raw_size <= MAX_PREVIEW_DECODED_BYTES:
                    return "DECODE_BUDGET"
                data = decompress_prediction_frame(data[4:], raw_size)
                if len(data) != raw_size or hashlib.sha256(data).hexdigest() != digest:
                    return "ARTIFACT_INVALID"
        record = dict(row, fingerprint=fp)
        output = TaggerRegistry.decode_output(data, record)
        TaggerRegistry.validate_payload(output, record, {"sha256": row["asset_sha256"]}, fp, manifest)
    except TimeoutError:
        return "VERIFY_BUDGET"
    except OverflowError:
        return "BYTE_BUDGET"
    except (OSError, ImportError, sqlite3.DatabaseError):
        return "ARTIFACT_UNAVAILABLE"
    except (ValueError, KeyError, TypeError, RecursionError, PVIError):
        return "ARTIFACT_INVALID"
    return None


def _coverage(c, tx, context, pointer, versions, assets, end):
    """Only a sealed ordered generation supports bounded per-source lookup."""
    if context.get("mode") != "SOURCE_SET" or not assets:
        return {}
    pub = c.source_sets.pub
    try:
        (row,) = pub.repo.rows(tx, "tag_projections", projection_id=pointer["projection_id"])
        if (
            row["source_set_id"] != context["source_set_id"]
            or row["taxonomy_revision"] != versions["taxonomy"]
        ):
            return {(aid, m["source_id"]): "STALE_CONTEXT" for aid in assets for m in context["members"]}
        if row["format_version"] != 3 or monotonic() >= end:
            return {}
        reader = pub.paged_reader(tx, row, sealed_only=True)
        if not reader or monotonic() >= end:
            return {}
        views = reader[0](assets)["source_views"]
        evidence = {}
        for member in context["members"]:
            sid = member["source_id"]
            source = views[sid]
            if source["profile_id"] != member["profile_id"] or source["fingerprint"] != member["fingerprint"]:
                continue
            for aid in assets:
                item = source["assets"].get(aid)
                if item is None or item.get("ready") is False:
                    evidence[aid, sid] = "ABSENT"
                elif item.get("ready") is True and row["prediction_revision"] == versions["prediction"]:
                    evidence[aid, sid] = "COVERED"
        return evidence
    except (PVIError, DBAPIError, KeyError, ValueError, TypeError, IndexError):
        return {}


def preview(
    c,
    library_id,
    *,
    sources=None,
    recipes=None,
    after="",
    expected=None,
    limit=8,
    time_ms=250,
    artifacts=16,
    byte_limit=1024 * 1024,
    pending_through=None,
    through=None,
    available_only=False,
    candidate_ids=None,
):
    """recipes maps source IDs to caller-selected exact registered recipe IDs.

    Counts describe this page only. READY reflects a verified owner artifact at
    the captured snapshot; filesystem input identity is a later execution guard.
    """
    if not (1 <= limit <= 128 and 1 <= time_ms <= 1000 and 0 <= artifacts <= 16 and 0 <= byte_limit <= 2**20):
        raise ValueError("invalid preview budget")
    if after and expected is None:
        raise ValueError("continuation requires a snapshot")
    start = monotonic()
    end = start + time_ms / 1000
    usage = dict(queries=0, bytes=0, artifacts=0, row_bytes=0)
    results = []

    def traced(_):
        usage["queries"] += 1

    def incomplete(reason):
        return dict(complete=False, verification_complete=False, reason=reason, pairs=[], usage=usage)

    try:
        with c.store.read() as tx:
            db = tx.connection
            raw = db.connection.driver_connection
            old_timeout = raw.execute("PRAGMA busy_timeout").fetchone()[0]
            raw.execute(f"PRAGMA busy_timeout={int(time_ms)}")
            raw.set_trace_callback(traced)
            raw.set_progress_handler(lambda: int(monotonic() >= end), 500)
            # Production model manifests and authenticated projection records can
            # exceed 1 MiB. The page still accounts for candidate rows separately.
            old_limit = raw.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024 * 1024)
            try:

                def rows(sql, params=()):
                    if monotonic() >= end:
                        raise TimeoutError
                    batch = []
                    with db.exec_driver_sql(sql, params) as cursor:
                        for row in cursor.mappings():
                            usage["row_bytes"] += sys.getsizeof(row) + sum(
                                sys.getsizeof(v) for v in row.values()
                            )
                            if usage["row_bytes"] > 4 * 1024 * 1024:
                                raise PVIError("ROW_MEMORY_BUDGET", "规划页超过行数据预算", 409)
                            batch.append(row)
                    return batch

                libraries = rows(
                    "SELECT enabled,revision,retired_at FROM libraries WHERE library_id=?", (library_id,)
                )
                if not libraries:
                    return incomplete("LIBRARY_NOT_FOUND")
                lib = libraries[0]
                context = c.ingest_tagging.context(tx)
                members = [m for m in context["members"] if sources is None or m["source_id"] in sources]
                if sources is not None and set(sources) != {m["source_id"] for m in members}:
                    return incomplete("SOURCE_NOT_ACTIVE")
                pointer = rows(
                    "SELECT a.projection_id,p.prediction_revision FROM tag_source_active a "
                    "LEFT JOIN tag_projections p USING(projection_id) WHERE singleton=1"
                )[0]
                versions = dict(db.exec_driver_sql("SELECT name,value FROM revisions").all())
                snapshot = dict(
                    library_id=library_id,
                    library_revision=lib["revision"],
                    context=context,
                    revisions=versions,
                    projection=dict(pointer),
                    sources=[m["source_id"] for m in members],
                    recipes=dict(recipes or {}),
                )
                if expected is not None and expected != snapshot:
                    stale = (
                        expected.get("context") != context
                        or expected.get("projection") != dict(pointer)
                        or expected.get("revisions", {}).get("taxonomy") != versions.get("taxonomy")
                    )
                    return incomplete("SNAPSHOT_CHANGED") | {
                        "publication": "STALE_CONTEXT" if stale else "UNKNOWN"
                    }
                page_rows = _PAGE_ROWS + (" AND f.status='AVAILABLE'" if available_only else "")
                if candidate_ids is not None:
                    page = rows(
                        page_rows + " AND f.asset_id IN (SELECT value FROM json_each(?))" + _PAGE_ORDER,
                        (library_id, after, json.dumps(candidate_ids), limit + 1),
                    )
                elif pending_through:
                    page = rows(
                        page_rows + _PENDING_FILTER + _PAGE_ORDER,
                        (
                            library_id,
                            after,
                            pending_through,
                            json.dumps([m["profile_id"] for m in members]),
                            after,
                            pending_through,
                            limit + 1,
                        ),
                    )
                elif through is not None:
                    page = rows(page_rows + " AND f.asset_id<=?" + _PAGE_ORDER, (library_id, after, through, limit + 1))
                else:
                    page = rows(page_rows + _PAGE_ORDER, (library_id, after, limit + 1))
                more = len(page) > limit
                page = page[:limit]
                assets = {r["asset_id"]: r for r in page}
                ids = json.dumps(list(assets))
                pending = read_pending(tx)
                publish_targets = {}
                if pending and matches_pointer(pending, context):
                    publish_targets = dict(
                        db.exec_driver_sql(
                            """
                        SELECT i.value,CAST(s.value AS INTEGER) FROM json_each(?) i
                        JOIN app_state s ON s.name='automatic-tag-publication:'||i.value
                    """,
                            (ids,),
                        ).all()
                    )
                # The original protection verifier loads complete manifests and TEST pools.
                # Bound its inputs before invoking it; never truncate a protected pool.
                (sizes,) = rows("""SELECT
                    (SELECT coalesce(sum(length(CAST(manifest_json AS blob))),0) FROM retrieval_batches) +
                    (SELECT coalesce(sum(length(CAST(source_json AS blob))),0) FROM annotation_projects
                     WHERE purpose='TEST') AS bytes,
                    (SELECT count(*) FROM annotation_project_assets WHERE project_id IN
                        (SELECT project_id FROM annotation_projects WHERE purpose='TEST')) AS members,
                    (SELECT count(*) FROM annotation_projects WHERE purpose='TEST') AS projects""")
                blocked = None
                if sizes["bytes"] <= 131072 and sizes["members"] <= 512 and sizes["projects"] <= 8:
                    blocked = c.ingest_tagging.protection.blocked(tx, list(assets.values()))
                plans = []
                for m in members:
                    sid, pid, fp = m["source_id"], m["profile_id"], m["fingerprint"]
                    recipe = (recipes or {}).get(sid)
                    runs = rows(ACTIVE_RUNS, (pid,))
                    busy = None
                    if (
                        len(runs) <= 4
                        and all(r["manifest_json"] for r in runs)
                        and sum(len(r["manifest_json"]) for r in runs) <= 131072
                    ):
                        busy = {
                            a["asset_id"]
                            for r in runs
                            for a in checked(r["manifest_json"], r["checksum"])["assets"]
                            if a["asset_id"] in assets
                        }
                    cap = 4 * limit
                    candidates = rows(PAIRS, (ids, fp, pid, cap + 1))
                    groups = {}
                    for row in candidates:
                        groups.setdefault(row["aid"], []).append(row)
                    abandoned = (
                        cancelled_owners(
                            tx,
                            library_id,
                            m,
                            context,
                            [
                                assets[aid]
                                for aid, items in groups.items()
                                if aid not in (busy or ())
                                and len(items) == 1
                                and items[0]["state"] == "PENDING"
                                and not items[0]["assigned"]
                                and not items[0]["prediction_id"]
                                and not items[0]["cleaned"]
                            ],
                        )
                        if context.get("mode") == "SOURCE_SET"
                        else {}
                    )
                    allowed = (
                        {recipe}
                        if recipe
                        else {
                            r["execution_recipe_id"]
                            for r in candidates
                            if r["state"] == "READY"
                            and r["assigned"] == r["prediction_id"]
                            and r["execution_recipe_id"]
                        }
                    )
                    if fp == pixai_compat.SOURCE and recipe == pixai_compat.NEW_GPU:
                        allowed.add(pixai_compat.OLD_GPU)
                    # Device selection constrains new work, never relabel existing results.
                    allowed.update(
                        r["execution_recipe_id"] for r in candidates
                        if r["state"] == "READY" and r["assigned"] == r["prediction_id"]
                        and pixai_compat.retains_assignment(fp, recipe, r["execution_recipe_id"])
                    )
                    verified = set()
                    for identity in sorted(allowed)[:8 if fp in (pixai_compat.SOURCE, pixai_compat.RUNTIME) else 4]:
                        try:
                            c.ingest_tagging.vision.execution_recipe(tx, identity, fp)
                        except PVIError:
                            continue
                        verified.add(identity)
                    fixed = not recipe and any(
                        r["state"] == "READY" and r["assigned"] == r["prediction_id"]
                        and r["prediction_id"] and r["execution_recipe_id"] is None
                        for r in candidates
                    )
                    manifest = c.ingest_tagging.vision.manifest(tx, fp) if verified or fixed else None
                    if manifest:
                        if fixed and manifest.get("adapter_id") == "onnx-tagger-v1":
                            # Fixed WD results predate execution recipes. Only
                            # verify the bound READY result for this profile.
                            verified.add(None)
                        if manifest["output_dimension"] != len(manifest["label_data"]):
                            return incomplete("MODEL_MANIFEST_INVALID")
                        manifest = {k: manifest[k] for k in ("preprocess", "labels", "output_dimension")}
                        manifest["label_data"] = range(manifest["output_dimension"])
                    plans.append(
                        (sid, fp, recipe, verified, manifest, busy, groups, len(candidates) > cap, abandoned)
                    )
                coverage_ids = {
                    aid
                    for _, _, _, _, _, _, groups, overflow, _ in plans
                    if not overflow
                    for aid, records in groups.items()
                    if any(r["state"] == "READY" for r in records)
                }
                coverage = _coverage(c, tx, context, pointer, versions, sorted(coverage_ids)[:16], end)
            finally:
                raw.set_progress_handler(None, 0)
                raw.set_trace_callback(None)
                raw.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, old_limit)
                raw.execute(f"PRAGMA busy_timeout={old_timeout}")
    except TimeoutError:
        return incomplete("TIME_BUDGET")
    except (DBAPIError, PVIError, ValueError, KeyError, TypeError, RecursionError) as exc:
        if monotonic() >= end:
            return incomplete("TIME_BUDGET")
        return incomplete(getattr(exc, "code", None) if isinstance(exc, PVIError) else "DB_UNVERIFIED")
    finally:
        usage["db_ms"] = round((monotonic() - start) * 1000, 3)

    published = pointer["prediction_revision"]
    for sid, fp, recipe, verified, manifest, busy, groups, overflow, abandoned in plans:
        for aid, asset in assets.items():
            state, reason = "UNKNOWN", "EVIDENCE_INCOMPLETE"
            if not lib["enabled"] or lib["retired_at"] or asset["hidden"] or not asset["available"]:
                state, reason = "EXCLUDED", "ASSET_UNAVAILABLE"
            elif blocked is None or asset["hidden"] is None:
                reason = "ELIGIBILITY_UNKNOWN"
            elif aid in blocked:
                state, reason = "EXCLUDED", "PROTECTED"
            elif busy is None or overflow:
                reason = "QUERY_BUDGET"
            elif aid in busy:
                state, reason = "IN_FLIGHT", "ACTIVE_RUN"
            elif recipe and recipe not in verified:
                reason = "RECIPE_UNKNOWN"
            else:
                candidates = groups[aid]
                row = candidates[0]
                if not row["prediction_id"] and row["state"] is None:
                    state, reason = "MISSING", "NO_RESULT"
                elif aid in abandoned:
                    state, reason = "MISSING", "CANCELLED_RUN_PENDING"
                elif not row["prediction_id"] and row["state"] in {"PENDING", "RUNNING"}:
                    reason = "PENDING_OWNERSHIP_UNKNOWN"
                elif not row["prediction_id"] and row["state"] == "UNSUPPORTED":
                    state, reason = "EXCLUDED", "PERMANENT_ITEM_FAILURE"
                else:
                    for candidate in candidates:
                        assigned = (
                            candidate["state"] == "READY"
                            and candidate["assigned"] == candidate["prediction_id"]
                        )
                        if candidate["execution_recipe_id"] not in verified or (
                            not assigned and (not recipe or not pixai_compat.accepts(
                                fp, recipe, candidate["execution_recipe_id"]
                            ))
                        ):
                            reason = "RECIPE_UNKNOWN"
                            continue
                        if candidate["asset_sha256"] != asset["sha256"] or candidate["cleaned"]:
                            reason = "IDENTITY_OR_CLEANUP"
                            break
                        reason = _verify(
                            c.settings.data_dir, candidate, manifest, fp, usage, end, artifacts, byte_limit
                        )
                        if reason is None:
                            state = "READY" if assigned else "REUSABLE"
                            reason = "VERIFIED_REGISTERED_BYTES"
                        break
                    else:
                        if (
                            recipe in verified
                            and row["state"] is None
                            and all(
                                r["execution_recipe_id"]
                                and r["execution_recipe_id"] != recipe
                                and r["asset_sha256"] == asset["sha256"]
                                and not r["cleaned"]
                                for r in candidates
                            )
                        ):
                            state, reason = "MISSING", "NO_EXACT_RECIPE"
            publication_state = coverage.get((aid, sid), "UNKNOWN")
            if state != "READY" and publication_state != "STALE_CONTEXT":
                publication_state = "UNKNOWN"
            elif publication_state == "ABSENT":
                publication_state = "GAP"
            results.append(
                dict(
                    asset_id=aid,
                    sha256=asset["sha256"],
                    source_id=sid,
                    state=state,
                    reason=reason,
                    publication=publication_state,
                    next_step=NEXT_STEP.get(state, NEXT_STEP.get(reason, "VERIFY_AGAIN")),
                )
            )
    publication_due = [
        aid for aid, revision in publish_targets.items() if published is None or published < revision
    ]
    publication = (
        "WATERMARK_BEHIND"
        if published is None or published < versions["prediction"]
        else "COVERAGE_UNVERIFIED"
    )
    counts = dict(Counter(r["state"] for r in results))
    usage["elapsed_ms"] = round((monotonic() - start) * 1000, 3)
    return dict(
        snapshot=snapshot,
        pairs=results,
        counts=counts,
        source_counts={
            m["source_id"]: dict(Counter(r["state"] for r in results if r["source_id"] == m["source_id"]))
            for m in members
        },
        verification_complete=not counts.get("UNKNOWN"),
        publication=publication,
        publication_due_assets=publication_due,
        verified_artifacts=sum(n for k, n in counts.items() if k in {"READY", "REUSABLE"}),
        path_count=sum(r["paths"] for r in page),
        asset_count=len(page),
        pair_count=len(results),
        faces={i: "HISTORICAL_RECEIPT" if r["face_job"] else "NO_RECEIPT" for i, r in assets.items()},
        unknown_fraction=counts.get("UNKNOWN", 0) / len(results) if results else 0,
        complete=not more,
        next_after=page[-1]["asset_id"] if more else None,
        usage=usage,
    )
