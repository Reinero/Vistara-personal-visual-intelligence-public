"""Manual registered-asset tag completion. Each mutating branch rechecks the owner's inputs."""

import json
from collections import Counter
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from pvi_core.assets.source_io import source_binding_stamp
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.taxonomy.source_input_artifact import prepare as prepare_input
from pvi_core.workflows.collection_task_plan import preview
from pvi_core.workflows.manual_tag_prediction import asset_reason, check_context, dispatch_missing


def _guard(plan, library_id, source_id):
    snap = plan["snapshot"]
    require(snap["library_id"] == library_id and source_id in snap["sources"], "SELECTION_STALE")
    member = next(m for m in snap["context"]["members"] if m["source_id"] == source_id)
    return dict(
        library_id=library_id,
        profile_id=member["profile_id"],
        context=snap["context"],
        library_revision=snap["library_revision"],
        catalog_revision=snap["revisions"]["catalog"],
        taxonomy_revision=snap["revisions"]["taxonomy"],
        projection_id=snap["projection"]["projection_id"],
        exact_missing=[],
        target={"fingerprint": member["fingerprint"], "recipe_id": snap["recipes"].get(source_id)},
    )


def _eligible(c, tx, guard, asset):
    check_context(c.ingest_tagging, tx, guard, compute=False)
    require(not c.ingest_tagging.protection.blocked(tx, [asset]), "PROTECTED_EVALUATION_ASSET")
    reason = asset_reason(tx, guard, asset, pending=None)
    require(not reason, reason or "ASSET_NOT_AVAILABLE")


def _candidate(c, tx, guard, asset):
    _eligible(c, tx, guard, asset)
    aid = asset["asset_id"]
    target = guard["target"]
    require(target["recipe_id"], "MODEL_EXECUTION_RECIPE_REQUIRED")
    require(
        not tx.connection.execute(
            text("SELECT 1 FROM app_state WHERE name=:key"), {"key": "tag-cleanup:" + aid}
        ).scalar(),
        "RESULT_CLEANED",
    )
    artifact = c.taggers.cached(tx, asset["sha256"], target["fingerprint"], target["recipe_id"])
    require(artifact and artifact["asset_id"] == aid, "PREDICTION_CACHE_MISS")
    c.taggers.verify_publication_recipe(
        tx, dict(profile_id=guard["profile_id"], fingerprint=target["fingerprint"]), artifact
    )
    c.taggers.validated_output(tx, artifact, asset, target["fingerprint"])
    assignment = c.tags.assignment_view(tx, guard["profile_id"], aid)
    if assignment and assignment[0]["state"] == "READY":
        require(assignment[0]["prediction_id"] == artifact["prediction_id"], "ASSIGNMENT_CHANGED")
        return artifact, True
    require(not assignment or assignment[0]["state"] not in {"PENDING", "RUNNING"}, "PREDICTION_BUSY")
    c.tagging.check_overlap(tx, dict(profile_id=guard["profile_id"], assets=[asset]))
    return artifact, False


def _link(c, guard, asset, on_link):
    with c.store.read() as tx:
        artifact, ready = _candidate(c, tx, guard, asset)
        if ready:
            return False
        copies = [
            r
            for r in c.assets.detail(tx, asset["asset_id"])["files"]
            if r["enabled"] and r["status"] == "AVAILABLE" and r["library_id"] == guard["library_id"]
        ]
    error = "ASSET_NOT_AVAILABLE"
    for copy in copies:
        path = Path(copy["normalized_path"])
        try:
            signature = source_binding_stamp(path)
            c.assets.files.stream_source(
                path, Path(copy["root"]), c.assets.files.source_limit("tag"), expected=asset["sha256"]
            )
            require(signature == source_binding_stamp(path), "CHANGED_DURING_READ")
            break
        except (OSError, PVIError) as exc:
            error = getattr(exc, "code", "ASSET_NOT_AVAILABLE")
    else:
        raise PVIError(error, "无法核验本合集的原图", 409)
    with c.store.write() as tx:
        current, ready = _candidate(c, tx, guard, asset)
        bound = tx.connection.execute(
            text("""
            SELECT 1 FROM asset_files WHERE file_id=:fid AND library_id=:lib AND asset_id=:aid
              AND normalized_path=:path AND status='AVAILABLE'
        """),
            dict(
                fid=copy["file_id"],
                lib=guard["library_id"],
                aid=asset["asset_id"],
                path=copy["normalized_path"],
            ),
        ).scalar()
        require(bound, "ASSET_NOT_AVAILABLE")
        require(current == artifact and signature == source_binding_stamp(path), "SELECTION_STALE")
        if ready:
            return False
        c.tags.assignment(
            tx, guard["profile_id"], asset["asset_id"], "READY", prediction_id=current["prediction_id"]
        )
        c.store.bump(tx, "prediction")
        if on_link is not None:
            on_link(tx, asset["asset_id"])
        require(signature == source_binding_stamp(path), "FILE_CHANGED_SINCE_PREVIEW")
    return True


def link_reusable(c, library_id, source_id, plan, *, on_link=None):
    guard = _guard(plan, library_id, source_id)
    linked, already, failed = [], [], {}
    rows = [r for r in plan["pairs"] if r["source_id"] == source_id and r["state"] == "REUSABLE"]
    require(len(rows) <= 128, "SELECTION_TOO_LARGE")
    for row in rows:
        aid = row["asset_id"]
        try:
            changed = _link(c, guard, {"asset_id": aid, "sha256": row["sha256"]}, on_link)
        except SQLAlchemyError:
            failed[aid] = "DATABASE_ERROR"
        except (OSError, PVIError) as exc:
            failed[aid] = getattr(exc, "code", "ASSET_NOT_AVAILABLE")
        else:
            (linked if changed else already).append(aid)
    return dict(linked=linked, already_ready=already, failed=failed)


def guard_publication(owner, tx, frozen):
    review = frozen["manual_review"]
    check_context(owner, tx, review["guard"], compute=False)
    require(owner.store.revision(tx, "prediction") == frozen["prediction_revision"], "SELECTION_STALE")
    # A source-set build may expose saved outputs outside the requested page.
    output_assets = (
        {"asset_id": r["asset_id"], "sha256": r["asset_sha256"]}
        for source in frozen["sources"]
        for r in source["outputs"]
    )
    require(not owner.protection.blocked(tx, output_assets), "PROTECTED_EVALUATION_ASSET")
    require(
        owner.sources._assignment_revisions(tx, frozen) == review["assignment_revisions"], "SELECTION_STALE"
    )
    # Validate the reviewed bindings a page at a time inside the publication CAS.
    for start in range(0, len(review["assignments"]), 256):
        rows = review["assignments"][start : start + 256]
        missing = tx.connection.exec_driver_sql(
            """
            SELECT 1 FROM json_each(?) i LEFT JOIN tag_prediction_assignments a
            ON a.asset_id=json_extract(i.value,'$[0]') AND a.profile_id=json_extract(i.value,'$[1]')
            WHERE a.state IS NOT 'READY' OR a.prediction_id IS NOT json_extract(i.value,'$[2]') LIMIT 1
        """,
            (json.dumps(rows),),
        ).first()
        require(not missing, "ASSIGNMENT_CHANGED")
    for start in range(0, len(review["assets"]), 256):
        rows = review["assets"][start : start + 256]
        reason = tx.connection.exec_driver_sql(
            """
            WITH wanted AS (SELECT json_extract(value,'$.asset_id') aid,json_extract(value,'$.sha256') sha FROM json_each(?))
            SELECT CASE WHEN clean.name IS NOT NULL THEN 'RESULT_CLEANED' ELSE 'ASSET_NOT_AVAILABLE' END
            FROM wanted LEFT JOIN assets a ON a.asset_id=aid LEFT JOIN asset_visibility v ON v.asset_id=aid
            LEFT JOIN app_state clean ON clean.name='tag-cleanup:'||aid
            WHERE clean.name IS NOT NULL OR a.sha256 IS NOT sha OR v.hidden IS NOT 0 OR a.retired_at IS NOT NULL
            OR NOT EXISTS (SELECT 1 FROM asset_files f WHERE f.asset_id=aid AND f.library_id=? AND f.status='AVAILABLE')
            LIMIT 1
        """,
            (json.dumps(rows), review["guard"]["library_id"]),
        ).scalar()
        require(not reason, reason or "ASSET_NOT_AVAILABLE")


def _building(c, tx, token):
    row = tx.connection.exec_driver_sql("""
        SELECT job_id,payload_json FROM jobs WHERE kind='workflows.tags.source_set_build'
        AND state IN ('QUEUED','RUNNING') ORDER BY created_at LIMIT 1""").first()
    if row is None:
        return None
    payload = json.loads(row.payload_json)
    if payload.get("purpose") == "manual_tag_review" and payload.get("review_token") == token:
        return {"state": "PUBLISHING", "job_id": row.job_id}
    return {"state": "WAITING_FOR_BUILD", "blocking_job_id": row.job_id}


def _check_sources(sources):
    require(
        isinstance(sources, (list, tuple)) and 1 <= len(sources) <= 2 and len(set(sources)) == len(sources),
        "MODEL_SELECTION_REQUIRED",
    )


def review_tags(c, library_id, sources, *, recipes=None, approval=None, limit=8, after="", expected=None):
    """Preview returns the digest of the full proposed projection. Confirm supplies that digest."""
    _check_sources(sources)
    plan = preview(
        c, library_id, sources=sources, recipes=recipes, limit=limit, after=after, expected=expected
    )
    if "snapshot" not in plan:
        return {"state": plan.get("publication", "UNKNOWN"), "reason": plan["reason"]}
    pairs = plan["pairs"]
    gaps = [r for r in pairs if r["state"] == "READY" and r["publication"] == "GAP"]
    result = dict(
        pairs=[{k: r[k] for k in ("asset_id", "source_id", "state", "publication")} for r in pairs],
        next_after=plan["next_after"],
    )
    if not pairs:
        return result | {"state": "NO_WORK"}
    if any(r["state"] == "IN_FLIGHT" for r in pairs):
        return result | {"state": "WAITING_FOR_PREDICTION"}
    if not gaps:
        covered = sum(r["publication"] == "COVERED" for r in pairs)
        state = (
            "COVERED"
            if pairs and covered == len(pairs)
            else "STALE_CONTEXT"
            if any(r["publication"] == "STALE_CONTEXT" for r in pairs)
            else "PARTIAL"
            if covered
            else "UNKNOWN"
        )
        return result | {"state": state}
    return review_gaps(c, library_id, sources, plan, gaps, recipes, approval, result)


def review_gaps(c, library_id, sources, plan, gaps, recipes, approval, result, *, on_queue=None):
    """Confirm only server-verified gaps from one consistent coverage sweep."""
    owner = c.source_sets
    guard = _guard(plan, library_id, gaps[0]["source_id"])
    assets = list({r["asset_id"]: {"asset_id": r["asset_id"], "sha256": r["sha256"]} for r in gaps}.values())
    targets = sorted((r["asset_id"], r["source_id"]) for r in gaps)
    with c.store.read() as tx:
        check_context(c.ingest_tagging, tx, guard, compute=False)
        require(
            c.store.revision(tx, "prediction") == plan["snapshot"]["revisions"]["prediction"],
            "SELECTION_STALE",
        )
        frozen = owner.freeze(tx, guard["context"]["source_set_id"])
        revisions = owner._assignment_revisions(tx, frozen)
        coverage = owner.coverage(frozen, assets, tx=tx)
        bindings = []
        wanted = set(targets)
        for source in frozen["sources"]:
            sid = source["member"]["source_id"]
            profile = source["profile"]
            selected = {r["asset_id"]: r for r in source["outputs"] if (r["asset_id"], sid) in wanted}
            for assigned in source["assignments"]:
                aid = assigned["asset_id"]
                if (aid, sid) not in wanted:
                    continue
                artifact = selected.get(aid)
                require(
                    assigned["state"] == "READY"
                    and artifact
                    and artifact["prediction_id"] == assigned["prediction_id"]
                    and artifact["fingerprint"] == profile["fingerprint"]
                    and (not (recipes or {}).get(sid) or artifact["execution_recipe_id"] == recipes[sid]),
                    "ASSIGNMENT_CHANGED",
                )
                bindings.append([aid, profile["profile_id"], artifact["prediction_id"]])
        require(len(bindings) == len(targets), "ASSIGNMENT_CHANGED")
        token = checksum([guard, targets, assets, frozen, revisions, bindings])
        frozen["manual_review"] = dict(
            guard=guard,
            assets=assets,
            targets=targets,
            assignments=bindings,
            assignment_revisions=revisions,
            token=token,
        )
        if len(targets) > 1024:
            frozen["paged_manual_review"] = True
        guard_publication(c.ingest_tagging, tx, frozen)
        busy = _building(c, tx, token)
        if busy:
            return result | busy
    result.update(
        library_id=library_id,
        source_set_id=frozen["source_set_id"],
        requested_sources=list(sources),
        review=token,
        coverage=coverage,
        previous_projection=guard["projection_id"],
        target_watermark=frozen["prediction_revision"],
        projection_assets=len(frozen["assets"]),
    )
    if approval is None:
        return result | {"state": "AWAITING_REVIEW"}
    require(approval == token, "SELECTION_STALE", "发布输入已变化，请重新审核")
    prepared = (frozen, prepare_input(owner.vision.root, frozen), revisions)
    with c.store.write() as tx:
        guard_publication(c.ingest_tagging, tx, frozen)
        busy = _building(c, tx, token)
        if busy:
            return result | busy
        queued = owner.accept_activation(tx, prepared, purpose="manual_tag_review")
        if on_queue is not None:
            on_queue(tx, queued)
    return result | queued | {"state": "PUBLISHING"}


def complete_tags(c, library_id, sources, *, recipes=None, limit=8, after="", expected=None):
    """Execute a bounded page. Publication always requires separate review/confirmation."""
    _check_sources(sources)
    plan = preview(
        c, library_id, sources=sources, recipes=recipes, limit=limit, after=after, expected=expected
    )
    if "snapshot" not in plan:
        return dict(state="UNVERIFIED", reason=plan["reason"], sources={})
    reports, partial, running, next_after = execute_page(c, library_id, sources, plan)
    # A link advances the prediction watermark. Issue a new continuation
    # snapshot only if the catalog, source, and all other version guards agree.
    continuation = plan["snapshot"]
    if any(r["linked"] for r in reports.values()):
        latest = preview(c, library_id, sources=sources, recipes=recipes, limit=1, artifacts=0).get(
            "snapshot"
        )
        if latest:
            updated = dict(continuation["revisions"], prediction=latest["revisions"]["prediction"])
            if continuation | {"revisions": updated} == latest:
                continuation = latest
    publication = {"state": "WAITING_FOR_PREDICTION"} if running else {"state": "UNKNOWN"}
    if not running:
        try:
            publication = review_tags(
                c, library_id, sources, recipes=recipes, limit=limit, after=after, expected=continuation
            )
        except (PVIError, OSError, SQLAlchemyError) as exc:
            publication = {
                "state": "REVIEW_FAILED",
                "reason": getattr(exc, "code", None) or type(exc).__name__,
            }
    for sid, report in reports.items():
        report["publication"] = dict(
            Counter(r["publication"] for r in publication.get("pairs", []) if r["source_id"] == sid)
        )
        report["publication_state"] = (
            "COVERED" if report["publication"].get("COVERED") == plan["asset_count"] else publication["state"]
        )
        report["predictions_saved"] = (
            len(report["linked"])
            + report["planned"].get("READY", 0)
            + sum(r["reason"] == "ALREADY_READY" for r in report["skipped"])
        )
    return dict(
        library_id=library_id,
        sources=reports,
        publication=publication,
        state="PARTIAL" if partial else "PREDICTING" if running else publication["state"],
        next_after=next_after,
        snapshot=continuation,
    )


def execute_page(c, library_id, sources, plan, *, on_link=None, on_queue=None, stopping=None):
    next_after = plan["next_after"]
    reports = {}
    partial = False
    running = False
    for sid in sources:
        rows = [r for r in plan["pairs"] if r["source_id"] == sid]
        single = plan | {"pairs": rows, "snapshot": plan["snapshot"] | {"sources": [sid]}}
        counts = dict(Counter(r["state"] for r in rows))
        report = dict(
            planned=counts,
            linked=[],
            dispatched=0,
            job_id=None,
            run_id=None,
            skipped=[
                {"asset_id": r["asset_id"], "state": r["state"], "reason": r["reason"]}
                for r in rows
                if r["state"] not in {"REUSABLE", "MISSING"}
            ],
            failed={},
            unknown=counts.get("UNKNOWN", 0),
        )
        reports[sid] = report
        try:
            link = link_reusable(
                c,
                library_id,
                sid,
                single,
                on_link=(lambda tx, aid: on_link(tx, sid, aid)) if on_link else None,
            )
            report.update(linked=link["linked"], failed=link["failed"])
            report["skipped"].extend(
                {"asset_id": aid, "reason": "ALREADY_READY"} for aid in link["already_ready"]
            )
            if counts.get("MISSING"):
                missing = single | {"pairs": [r for r in rows if r["state"] == "MISSING"]}
                dispatch = dispatch_missing(
                    c, library_id, sid, plan=missing, on_queue=on_queue, stopping=stopping
                )
                report.update({k: dispatch[k] for k in ("job_id", "run_id", "dispatched")})
                report["skipped"].extend(dispatch["skipped_items"])
                partial |= bool(dispatch["skipped_items"])
                if dispatch.get("remaining_asset_ids"):
                    report["remaining_asset_ids"] = dispatch["remaining_asset_ids"]
                    next_after = (
                        min(next_after, dispatch["next_after"]) if next_after else dispatch["next_after"]
                    )
            running |= bool(report["dispatched"] or counts.get("IN_FLIGHT"))
        except (PVIError, OSError, SQLAlchemyError) as exc:
            report["source_error"] = getattr(exc, "code", None) or type(exc).__name__
        partial |= bool(
            report["failed"] or report.get("source_error") or counts.get("UNKNOWN") or counts.get("EXCLUDED")
        )
    return reports, partial, running, next_after
