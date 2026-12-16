"""Manual registered-asset tag completion. Each mutating branch rechecks the owner's inputs."""

import json
from collections import Counter
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from pvi_core.assets.source_io import source_binding_stamp
from pvi_core.kernel import pixai_compat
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
        **({"catalog_scope": plan["catalog_scope"]} if "catalog_scope" in plan else {}),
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
    artifact = c.taggers.reusable_prediction(tx, asset["sha256"], target["fingerprint"], target["recipe_id"])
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
            if on_link and (
                isinstance(exc, InterruptedError)
                or getattr(exc, "code", None) in {"DATABASE_BUSY", "LEASE_LOST"}
            ):
                raise
            failed[aid] = getattr(exc, "code", "ASSET_NOT_AVAILABLE")
        else:
            (linked if changed else already).append(aid)
    return dict(linked=linked, already_ready=already, failed=failed)


def guard_publication(owner, tx, frozen):
    review = frozen["manual_review"]
    stage = review.get("stage")
    if stage:
        active = tx.connection.exec_driver_sql(
            """SELECT json_extract(checkpoint_json,'$.stage_id'),json_extract(checkpoint_json,'$.phase'),
                      json_extract(checkpoint_json,'$.approval') FROM jobs
               WHERE job_id=? AND cancel_requested=0 AND state IN ('QUEUED','RUNNING')""",
            (stage["operation"],),
        ).first()
        require(active and active[0] == stage["id"], "SELECTION_STALE")
        if active[1] in {"SUBMIT","PUBLISHING"}:
            require(active[2] == review["token"], "SELECTION_STALE")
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
            OR NOT EXISTS (SELECT 1 FROM asset_files f WHERE f.asset_id=aid AND (? OR f.library_id=?) AND f.status='AVAILABLE')
            LIMIT 1
        """,
            (json.dumps(rows), bool(stage), review["guard"]["library_id"]),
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


def _previous_input(owner, tx, guard):
    # Compare prediction identities with the exact input of the active generation.
    prior_id = tx.connection.exec_driver_sql(
        "SELECT build_id FROM tag_source_builds WHERE projection_id=? AND state!='RETIRED'",
        (guard["projection_id"],),
    ).scalar()
    require(prior_id or not guard["projection_id"], "STAGE_BASELINE_UNAVAILABLE")
    return owner.pub.frozen_input(tx, owner.pub.build(tx, prior_id)) if prior_id else None


def _only_verified_additions(owner, tx, frozen, guard, wanted):
    """A whole-index rebuild must not silently publish unrelated results."""
    try:
        prior = _previous_input(owner, tx, guard)
    except PVIError:
        return False
    if not prior or any(prior.get(k) != frozen.get(k) for k in (
        "source_set_id", "definition", "concepts", "corrections",
    )):
        return False

    def outputs(snapshot):
        return {(row["asset_id"], source["member"]["source_id"]): row["prediction_id"]
                for source in snapshot["sources"] for row in source["outputs"]}

    before, after = outputs(prior), outputs(frozen)
    return before.items() <= after.items() and after.keys() - before.keys() == wanted


def _stage_scope(owner, tx, frozen, guard, stage):
    prior = _previous_input(owner, tx, guard) or {"sources": []}

    def outputs(snapshot):
        return {
            (s["member"]["source_id"], r["asset_id"]): r for s in snapshot["sources"] for r in s["outputs"]
        }

    before, after = outputs(prior), outputs(frozen)
    current = set(
        tx.connection.exec_driver_sql(
            """
        SELECT x.prediction_id FROM job_items i JOIN tag_run_prediction_refs x
        ON x.run_id=json_extract(i.details_json,'$.run_id')
        JOIN tag_prediction_runs r ON r.run_id=x.run_id JOIN tag_prediction_artifacts t USING(prediction_id)
        WHERE i.job_id=? AND i.item_key BETWEEN 'child:' AND 'child;' AND t.created_at>=r.created_at
    """,
            (stage["operation"],),
        ).scalars()
    )
    changed = {
        key
        for key in before.keys() | after.keys()
        if before.get(key, {}).get("prediction_id") != after.get(key, {}).get("prediction_id")
    }
    affected = {aid for _, aid in changed}
    if guard["projection_id"]:
        old_events = {checksum(e): e["asset_id"] for e in prior.get("corrections", [])}
        new_events = {checksum(e): e["asset_id"] for e in frozen["corrections"]}
        affected.update(old_events[k] for k in old_events.keys() - new_events.keys())
        affected.update(new_events[k] for k in new_events.keys() - old_events.keys())
        if prior.get("definition") != frozen.get("definition") or prior.get("concepts") != frozen.get(
            "concepts"
        ):
            affected.update(aid for _, aid in before.keys() | after.keys())
    if guard["projection_id"]:

        def states(snapshot):
            return {
                (source["member"]["source_id"], row["asset_id"]): row["state"]
                for source in snapshot["sources"]
                for row in source["assignments"]
            }

        previous_states, target_states = states(prior), states(frozen)
        affected.update(
            aid
            for sid, aid in previous_states.keys() | target_states.keys()
            if previous_states.get((sid, aid)) != target_states.get((sid, aid))
        )
    memberships, libraries = {}, Counter()
    available = set()
    ordered = sorted(affected)
    for start in range(0, len(ordered), 256):
        for aid, lib, has_file in tx.connection.exec_driver_sql(
            """SELECT asset_id,library_id,max(status='AVAILABLE') FROM asset_files
               WHERE asset_id IN (SELECT value FROM json_each(?)) GROUP BY asset_id,library_id""",
            (json.dumps(ordered[start : start + 256]),),
        ):
            memberships.setdefault(aid, set()).add(lib)
            libraries[lib] += 1
            if has_file:
                available.add(aid)
    gaps, counts = [], Counter()
    for sid, aid in sorted(changed):
        row = after.get((sid, aid))
        if row is None:
            counts["removed"] += 1
            continue
        libs = memberships.get(aid, set())
        if row["prediction_id"] in current:
            bucket = "this_run"
        elif guard["library_id"] in libs:
            bucket = "backlog"
        else:
            bucket = "external" if libs else "unassigned"
        counts[bucket] += 1
        gaps.append(dict(asset_id=aid, source_id=sid, sha256=row["asset_sha256"]))
    summary = dict(
        counts,
        affected_assets=len(affected),
        effective_pairs=len(gaps),
        previous_ready=len({aid for _, aid in before}),
        target_ready=len({aid for _, aid in after}),
        libraries=dict(libraries),
        shared_assets=sum(len(v) > 1 for v in memberships.values()),
        unassigned_assets=len(affected) - len(memberships),
        unavailable_assets=len({r["asset_id"] for r in gaps} - available),
        included_run_pairs=sum(row["prediction_id"] in current for row in after.values()),
    )
    summary["library_names"] = {
        lib: name
        for lib, name in tx.connection.exec_driver_sql("SELECT library_id,display_name FROM libraries")
        if lib in libraries
    }
    return gaps, summary


def review_gaps(c, library_id, sources, plan, gaps, recipes, approval, result, *, on_queue=None, stage=None,
                auto_publish=False):
    """Confirm only server-verified gaps from one consistent coverage sweep."""
    owner = c.source_sets
    guard = _guard(plan, library_id, sources[0] if stage else gaps[0]["source_id"])
    with c.store.read() as tx:
        check_context(c.ingest_tagging, tx, guard, compute=False)
        require(
            c.store.revision(tx, "prediction") == plan["snapshot"]["revisions"]["prediction"],
            "SELECTION_STALE",
        )
        frozen = owner.freeze(tx, guard["context"]["source_set_id"], omit_unprocessed=True)
        if stage:
            gaps, summary = _stage_scope(owner, tx, frozen, guard, stage)
            result["stage_scope"] = summary
            parent_job = c.jobs.get(tx, stage["operation"])
            original_projection = parent_job["checkpoint"]["scan_checkpoint"].get(
                "projection", parent_job["payload"]["projection"]
            )
            if summary["unavailable_assets"] and approval is None:
                return result | {"state":"STAGE_UNVERIFIED", "reason":"ASSET_NOT_AVAILABLE"}

        assets = sorted(
            {r["asset_id"]: {"asset_id": r["asset_id"], "sha256": r["sha256"]} for r in gaps}.values(),
            key=lambda a: a["asset_id"],
        )
        targets = sorted((r["asset_id"], r["source_id"]) for r in gaps)
        revisions = owner._assignment_revisions(tx, frozen)
        coverage = owner.coverage(frozen, frozen["assets"] if stage else assets, tx=tx)
        if stage:
            parent = parent_job["checkpoint"]
            grouped = {}
            for source in frozen["sources"]:
                for output in source["outputs"]:
                    grouped[output["asset_id"]] = grouped.get(output["asset_id"], 0) + 1
            complete = {aid for aid, n in grouped.items() if n == len(sources)}
            library_assets = set(
                tx.connection.exec_driver_sql(
                    """SELECT DISTINCT f.asset_id FROM asset_files f JOIN assets a USING(asset_id)
                   WHERE f.library_id=? AND a.retired_at IS NULL""",
                    (library_id,),
                ).scalars()
            )
            summary["target_ready"] = coverage["any_source_ready"]
            if guard["projection_id"]:
                previous_coverage = tx.connection.exec_driver_sql(
                    "SELECT json_extract(data_json,'$.coverage.any_source_ready') FROM tag_projections WHERE projection_id=?",
                    (guard["projection_id"],),
                ).scalar()
                if previous_coverage is not None:
                    summary["previous_ready"] = previous_coverage
            summary.update(
                remaining_images=len(library_assets - complete),
                excluded_pairs=sum(t.get("excluded", 0) for t in parent["totals"].values()),
                unknown_pairs=sum(t.get("unknown", 0) for t in parent["totals"].values()),
                implicit_unprocessed=frozen.get("implicit_unprocessed", 0),
            )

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
                    and (
                        not (recipes or {}).get(sid)
                        or pixai_compat.retains_assignment(
                            profile["fingerprint"], recipes[sid], artifact["execution_recipe_id"]
                        )
                        or pixai_compat.accepts(profile["fingerprint"], recipes[sid], artifact["execution_recipe_id"])
                    ),
                    "ASSIGNMENT_CHANGED",
                )
                bindings.append([aid, profile["profile_id"], artifact["prediction_id"]])
        require(len(bindings) == len(targets), "ASSIGNMENT_CHANGED")
        token = checksum(
            [guard, targets, assets, frozen, revisions, bindings]
            + ([stage, summary, coverage] if stage else [])
        )
        frozen["manual_review"] = dict(
            guard=guard,
            assets=assets,
            targets=targets,
            assignments=bindings,
            assignment_revisions=revisions,
            token=token,
        )
        if stage:
            frozen["manual_review"].update(stage=stage, stage_scope=summary)
        if len(targets) > 1024:
            frozen["paged_manual_review"] = True
        guard_publication(c.ingest_tagging, tx, frozen)
        if stage and (
                not summary["affected_assets"]
                and not approval
                and original_projection == guard["projection_id"]
            ):
            return result | {"state":"STAGE_COVERED"}
        busy = _building(c, tx, token)
        if busy:
            return result | busy
        if auto_publish and not stage and approval is None:
            result["auto_verified"] = _only_verified_additions(owner, tx, frozen, guard, wanted)
    result.update(
        library_id=library_id,
        source_set_id=frozen["source_set_id"],
        requested_sources=list(sources),
        review=token,
        coverage=coverage,
        previous_projection=guard["projection_id"],
        target_watermark=frozen["prediction_revision"],
        projection_assets=len(frozen["assets"]) + frozen.get("implicit_unprocessed", 0),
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


def execute_page(c, library_id, sources, plan, *, on_link=None, on_queue=None, stopping=None, blocked_sources=None):
    next_after = plan["next_after"]
    reports = {}
    partial = False
    running = False
    for sid in sources:
        if stopping is not None and stopping.is_set():
            break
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
            if counts.get("MISSING") and not (stopping is not None and stopping.is_set()):
                if blocked_sources and sid in blocked_sources:
                    report.update(source_error=blocked_sources[sid]["code"], preflight=blocked_sources[sid])
                    partial = True
                    continue
                missing = single | {"pairs": [r for r in rows if r["state"] == "MISSING"]}
                dispatch = dispatch_missing(
                    c, library_id, sid, plan=missing, on_queue=on_queue, stopping=stopping
                )
                report.update({k: dispatch[k] for k in ("job_id", "run_id", "dispatched")})
                if dispatch.get("preflight"):
                    report["preflight"] = dispatch["preflight"]
                report["skipped"].extend(dispatch["skipped_items"])
                partial |= bool(dispatch["skipped_items"])
                if dispatch.get("remaining_asset_ids"):
                    report["remaining_asset_ids"] = dispatch["remaining_asset_ids"]
                    next_after = (
                        min(next_after, dispatch["next_after"]) if next_after else dispatch["next_after"]
                    )
            running |= bool(report["dispatched"] or counts.get("IN_FLIGHT"))
        except (PVIError, OSError, SQLAlchemyError) as exc:
            if on_queue and (
                isinstance(exc, InterruptedError)
                or getattr(exc, "code", None) in {"DATABASE_BUSY", "LEASE_LOST"}
            ):
                raise
            report["source_error"] = getattr(exc, "code", None) or type(exc).__name__
            if isinstance(exc, PVIError) and exc.details.get("stage") == "MODEL_PREFLIGHT":
                report["preflight"] = {"code": exc.code, **{
                    k: exc.details[k] for k in ("reason_code", "probe_attempts", "probe_ms", "elapsed_ms")
                    if k in exc.details
                }}
        partial |= bool(
            report["failed"] or report.get("source_error") or counts.get("UNKNOWN") or counts.get("EXCLUDED")
        )
    return reports, partial, running, next_after
