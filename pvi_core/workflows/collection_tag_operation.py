"""Durable, bounded collection-card tag operation. Read endpoints never advance work."""

import json
from collections import Counter

from sqlalchemy import text

from pvi_core.jobs import paused_permit
from pvi_core.kernel.execution_recipes import CPU_FALLBACK_MAX_IMAGES
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.workflows.collection_tag_progress import collection_progress
from pvi_core.workflows.collection_task_plan import preview
from pvi_core.workflows.manual_tag_completion import _previous_input, execute_page, review_gaps
from pvi_core.workflows.manual_tag_prediction import (
    GPU_JOB_MAX_IMAGES,
    automatic_projection_chain,
    catalog_scope,
    recipe_target,
    same_catalog,
)

KIND = "workflows.tags.collection_complete"
LEGACY_PAGE_SIZE = 8
PAGE_SIZE = CPU_FALLBACK_MAX_IMAGES
MAX_PAGE_RETRIES = 4
HELD = {"AWAITING_REVIEW", "REVIEW_FAILED"}


def _delta_assets(c, tx, snapshot, scope, include=()):
    """Reuse only exact published assignments from a sealed active generation."""
    owner = c.source_sets
    projection = snapshot["projection"]["projection_id"]
    context = snapshot["context"]
    if not projection or not owner.pub.sealed_members(tx, projection):
        return None
    prior = _previous_input(owner, tx, {"projection_id": projection})
    if not prior or prior["source_set_id"] != context["source_set_id"]:
        return None
    assets = dict(tx.connection.exec_driver_sql("""
        SELECT DISTINCT a.asset_id,a.sha256 FROM asset_files f JOIN assets a USING(asset_id)
        WHERE f.library_id=? AND f.status='AVAILABLE' AND a.retired_at IS NULL
    """, (snapshot["library_id"],)).all())
    if len(assets) != scope or not set(include).issubset(assets):
        return None
    targets = set(include)
    targets.update(c.ingest_tagging.protection.blocked(
        tx, ({"asset_id": aid, "sha256": sha} for aid, sha in assets.items())
    ))
    sources = {s["member"]["source_id"]: s for s in prior["sources"]}
    for member in context["members"]:
        source = sources.get(member["source_id"])
        if (not source or source["member"]["profile_id"] != member["profile_id"]
                or source["profile"]["fingerprint"] != member["fingerprint"]):
            return None
        published = {r["asset_id"]: (r["prediction_id"], r["asset_sha256"], r["checksum"])
                     for r in source["outputs"] if r["asset_sha256"] == assets.get(r["asset_id"])}
        ready = tx.connection.exec_driver_sql("""
            SELECT x.asset_id,x.prediction_id,t.asset_sha256,t.checksum FROM tag_prediction_assignments x
            JOIN asset_visibility v ON v.asset_id=x.asset_id AND v.hidden=0
            JOIN tag_prediction_artifacts t ON t.prediction_id=x.prediction_id AND t.asset_id=x.asset_id
            WHERE x.profile_id=? AND x.state='READY' AND t.fingerprint=?
              AND NOT EXISTS (SELECT 1 FROM app_state WHERE name='tag-cleanup:'||x.asset_id)
        """, (member["profile_id"], member["fingerprint"]))
        unchanged = {aid for aid, pid, sha, digest in ready if published.get(aid) == (pid, sha, digest)}
        targets.update(assets.keys() - unchanged)
        # Bound the persistent cursor and fall back to ordinary paging for bulk imports.
        if len(targets) > 1024 or len(targets) == scope:
            return None
    return sorted(targets)


def _over_budget(plan):
    return plan.get("reason") == "TIME_BUDGET" or any(
        pair["reason"] in {"VERIFY_BUDGET", "BYTE_BUDGET"} for pair in plan.get("pairs", ())
    )


def _preview_page(c, library_id, cp, snapshot):
    page_size = PAGE_SIZE if cp["phase"] == "PLAN" and not cp.get("prefix_end") else min(PAGE_SIZE, LEGACY_PAGE_SIZE)
    # A dense page cannot verify more than 16 existing predictions, even with
    # a longer timeout. Avoid repeatedly rereading those files on large rescans.
    dense = sum(cp.get("initial_ready_estimate", {}).values()) > (cp.get("scope_assets") or 0)
    if cp.get("plan_through") or dense:
        page_size = min(page_size, max(1, 16 // len(cp["names"])))
    kwargs = dict(
        sources=list(cp["names"]),
        recipes=cp["recipes"],
        limit=max(1, page_size >> cp.get("page_retries", 0)),
        expected=snapshot,
        after=cp["cursor"],
        pending_through=cp.get("prefix_end"),
        available_only=cp.get("available_only", False),
        candidate_ids=cp.get("delta_ids"),
    )
    if cp.get("plan_through"):
        kwargs["through"] = cp["plan_through"]
    plan = preview(c, library_id, time_ms=500, **kwargs)
    if _over_budget(plan) and not any(r["reason"] == "BYTE_BUDGET" for r in plan.get("pairs", ())):
        # Retry only a read-only page, before any business writes or GPU work.
        plan = preview(c, library_id, time_ms=1000, **kwargs)
    # Read bounded planning pages; submit one same-source GPU job per window.
    if (page_size == PAGE_SIZE and not cp.get("page_retries") and not cp.get("page_effects")
            and not cp.get("small_jobs") and not _over_budget(plan)
            and all(cp.get("model_preflight", {}).get(s, {}).get("device") == "gpu" for s in cp["names"])
            and any(pair["state"] == "MISSING" for pair in plan.get("pairs", ()))):
        for _ in range(1, GPU_JOB_MAX_IMAGES // PAGE_SIZE):
            if not plan.get("next_after"):
                break
            following = preview(c, library_id, time_ms=500, **(kwargs | {"after": plan["next_after"]}))
            if following.get("snapshot") != plan["snapshot"] or _over_budget(following):
                break
            plan = plan | {"pairs": plan["pairs"] + following["pairs"],
                           "asset_count": plan["asset_count"] + following["asset_count"],
                           "complete": following["complete"], "next_after": following["next_after"]}
    return plan


def accept(c, tx, library_id, *, auto_publish=False):
    c.scoped_ingest.guard_auto_off(tx)
    library = c.assets.library(tx, library_id)
    require(library["enabled"] and not library["retired_at"], "ASSET_NOT_AVAILABLE")
    active = tx.connection.execute(
        text("""
        SELECT job_id FROM jobs WHERE kind=:kind AND state IN ('QUEUED','RUNNING')
        AND json_extract(payload_json,'$.library_id')=:lib LIMIT 1"""),
        dict(kind=KIND, lib=library_id),
    ).scalar()
    if active:
        return {"operation_id": active}
    context = c.ingest_tagging.context(tx)
    require(context["mode"] == "SOURCE_SET", "SOURCE_CONTEXT_STALE")
    payload = dict(
        library_id=library_id,
        name=library["display_name"],
        context=context,
        catalog=c.store.revision(tx),
        catalog_scope=catalog_scope(c.store, tx, library_id),
        library_revision=library["revision"],
        taxonomy=c.store.revision(tx, "taxonomy"),
        projection=c.tags.sources.pointer(tx)["projection_id"],
    )
    if auto_publish:
        payload["auto_publish"] = True
    # Old releases closed an interrupted operation. Only an explicit new scan
    # may continue the latest matching receipt; never reopen it during startup.
    last = tx.connection.exec_driver_sql(
        """SELECT job_id FROM jobs WHERE kind=? AND json_extract(payload_json,'$.library_id')=?
           ORDER BY rowid DESC LIMIT 1""",
        (KIND, library_id),
    ).scalar()
    previous = c.jobs.get(tx, last) if last else None
    if previous and _resume_compatible_plan(c, tx, previous):
        return {"operation_id": last}
    retry_of = last if previous and _legacy_match(previous, {"payload_version": 1, **payload}) else None
    job = c.jobs.submit_collection_tags(tx, payload, retry_of=retry_of)
    return {"operation_id": job["job_id"]}


def _resume_compatible_plan(c, tx, job):
    """An explicit card start may continue a settled, superseded PLAN checkpoint."""
    cp = job["checkpoint"]
    if (job["state"] != "PARTIAL" or job["cancel_requested"]
            or (job["error"] or {}).get("code") != "SOURCE_CONTEXT_STALE"
            or cp.get("phase") != "PARTIAL" or not cp.get("cursor")
            or any(cp.get(k) for k in ("stage_id", "approval", "interrupted_page", "page_effects",
                                         "verification_snapshot", "verify", "waiting_job_ids", "prefix_end"))
            or not cp.get("gap_ordered") or "deferred_end" not in cp):
        return False
    cp["operation_id"] = job["job_id"]
    previous = cp.get("projection", job["payload"]["projection"])
    cp["phase"] = "PLAN"
    _versions(c, tx, job["payload"], cp)
    require(cp.get("projection") != previous, "SOURCE_CONTEXT_STALE")
    cp["errors"] = [code for code in cp["errors"] if code != "SOURCE_CONTEXT_STALE"]
    cp["scan_resumed_at"] = now()
    changed = tx.connection.exec_driver_sql(
        """UPDATE jobs SET state='QUEUED',attempts=0,lease_token=NULL,lease_owner=NULL,
           lease_until=NULL,boot_epoch=NULL,updated_at=?,error_json=NULL,checkpoint_json=?
           WHERE job_id=? AND state='PARTIAL' AND cancel_requested=0""",
        (now(), json.dumps(cp), job["job_id"]),
    )
    require(changed.rowcount == 1, "SELECTION_STALE")
    c.store.audit(tx, "workflows.tags.collection_resume", job["job_id"],
                  {"previous_projection": previous, "projection": cp["projection"]})
    return True


def _legacy_match(job, payload):
    cp = job["checkpoint"]
    return (
        job["kind"] == KIND
        and job["state"] == "PARTIAL"
        and not job["cancel_requested"]
        and (job["error"] or {}).get("code") == "PAGE_INTERRUPTED"
        and cp.get("phase") == "INTERRUPTED"
        and not cp.get("waiting_job_ids")
        and {k: v for k, v in job["payload"].items() if k != "catalog_scope"}
        == {k: v for k, v in payload.items() if k != "catalog_scope"}
    )


def _legacy_checkpoint(c, tx, job):
    old = operation(c, tx, job["retry_of"])
    require(_legacy_match(old, job["payload"]), "SELECTION_STALE")
    cp = old["checkpoint"]
    # Legacy totals include the settled children of the uncommitted page.
    # Carry their identities forward, never their leases or execution authority.
    limit = LEGACY_PAGE_SIZE * len(cp["names"])
    rows = tx.connection.exec_driver_sql(
        """WITH tail AS (
               SELECT item_key,details_json FROM job_items
               WHERE job_id=? AND item_key BETWEEN 'child:' AND 'child;' AND state='SUCCEEDED'
               ORDER BY rowid DESC LIMIT ?
           )
           SELECT json_extract(l.details_json,'$.source_id'), i.asset_id
           FROM tail l JOIN jobs j ON j.job_id=substr(l.item_key,7)
           JOIN job_items i ON i.job_id=j.job_id
           WHERE j.kind='workflows.tags.predict' AND i.state='SUCCEEDED' AND i.asset_id>?
           LIMIT ?""",
        (old["job_id"], len(cp["names"]), cp["cursor"], limit + 1),
    ).all()
    require(len(rows) <= limit and all(sid in cp["names"] for sid, _ in rows), "SELECTION_STALE")
    cp.update(
        phase="PLAN",
        resumed_from=old["job_id"],
        epoch=uid(),
        interrupted_page=True,
        page_effects=[[sid, aid] for sid, aid in rows],
    )
    if cp["cursor"] and any(t.get("unknown") for t in cp["totals"].values()):
        cp["prefix_end"], cp["cursor"] = cp["cursor"], ""
    return cp


def operation(c, tx, identity):
    job = c.jobs.get(tx, identity)
    require(job["kind"] == KIND, "JOB_NOT_FOUND", status=404)
    return job


def _stage_snapshot(snapshot):
    revisions = snapshot["revisions"]
    return snapshot | {
        "revisions": {k: revisions.get(k) for k in ("catalog", "taxonomy", "prediction", "source_registry")}
    }


def _leave_stage(cp):
    saved = cp.pop("scan_checkpoint")
    cp.pop("projection", None)
    cp.pop("taxonomy", None)
    for key in (
        "stage_id",
        "review",
        "approval",
        "publish_error",
        "verification_snapshot",
        "publication_job",
    ):
        cp.pop(key, None)
    cp.pop("stage_wait_started_at", None)
    cp.pop("stage_started_at", None)
    cp.update(saved, scan_resumed_at=now())


def command(c, tx, identity, action, approval=None):
    job = operation(c, tx, identity)
    cp = job["checkpoint"]
    request_key = "tag-stage-request:" + identity
    if action == "approve" and approval and approval == cp.get("last_stage_approval"):
        return {"operation_id": identity}
    if action == "stage_review":
        require(
            job["state"] in {"QUEUED", "RUNNING"}
            and (cp.get("phase", "PLAN") == "PLAN" or cp.get("stage_id")),
            "OPERATION_NOT_WAITING",
        )
        if not cp.get("stage_id"):
            tx.connection.exec_driver_sql(
                "INSERT OR IGNORE INTO app_state(name,value) VALUES(?,?)", (request_key, uid())
            )
    elif action == "return_to_scan":
        if cp.get("stage_id"):
            if cp["phase"] == "REVIEW" and job["state"] in {"RUNNING", "QUEUED"}:
                tx.connection.exec_driver_sql(
                    "INSERT OR REPLACE INTO app_state VALUES(?,?)",
                    ("tag-stage-return:" + identity, cp["stage_id"]),
                )
                return {"operation_id": identity}
            require(job["state"] == "QUEUED" and cp["phase"] in HELD, "OPERATION_NOT_WAITING")
            require(
                cp["scan_checkpoint"].get("projection", job["payload"]["projection"])
                == c.tags.sources.pointer(tx)["projection_id"],
                "SOURCE_CONTEXT_STALE",
            )
            _leave_stage(cp)
            tx.connection.exec_driver_sql(
                "UPDATE jobs SET checkpoint_json=? WHERE job_id=?", (json.dumps(cp), identity)
            )
        tx.connection.exec_driver_sql("DELETE FROM app_state WHERE name=?", (request_key,))
    elif action == "cancel":
        tx.connection.exec_driver_sql(
            "DELETE FROM app_state WHERE name IN (?,?)", (request_key, "tag-stage-return:" + identity)
        )
        c.jobs.cancel(tx, identity)
    else:
        if (
            action == "approve"
            and approval
            and approval == cp.get("approval")
            and cp.get("phase") not in HELD
        ):
            return {"operation_id": identity}
        require(job["state"] == "QUEUED" and cp.get("phase") in HELD, "OPERATION_NOT_WAITING")
        if action == "approve":
            require(
                cp["phase"] == "AWAITING_REVIEW" and approval and approval == cp["review"]["review"],
                "SELECTION_STALE",
            )
            if cp.get("stage_id"):
                try:
                    snapshot = _versions(c, tx, job["payload"], cp)
                    require(
                        _stage_snapshot(snapshot) == _stage_snapshot(cp["verification_snapshot"]),
                        "SELECTION_STALE",
                    )
                except PVIError as exc:
                    cp.pop("approval", None)
                    cp.pop("review", None)
                    cp.update(phase="REVIEW_FAILED", publish_error={"code": exc.code})
                else:
                    cp.update(phase="SUBMIT", approval=approval)
            else:
                cp.update(phase="SUBMIT", approval=approval)
        elif cp.get("stage_id"):
            cp.update(
                phase="REVIEW",
                verification_snapshot=None,
                projection=c.tags.sources.pointer(tx)["projection_id"],
                taxonomy=c.store.revision(tx, "taxonomy"),
            )
            cp.pop("approval", None)
        else:
            p = job["payload"]
            require(
                c.ingest_tagging.matches(tx, p["context"])
                and same_catalog(c.store, tx, p["library_id"], p["catalog"], p.get("catalog_scope")),
                "SELECTION_STALE",
            )
            cp.update(
                phase="VERIFY",
                cursor="",
                verify={},
                epoch=uid(),
                verification_snapshot=None,
                projection=c.tags.sources.pointer(tx)["projection_id"],
                taxonomy=c.store.revision(tx, "taxonomy"),
            )
            cp.pop("publish_error", None)
            cp.pop("review", None)
            cp.pop("approval", None)
        tx.connection.execute(
            text("UPDATE jobs SET checkpoint_json=:cp WHERE job_id=:j AND state='QUEUED'"),
            dict(cp=json.dumps(cp), j=identity),
        )
    return {"operation_id": identity}


def detail(c, tx, identity, after="", limit=30):
    job = operation(c, tx, identity)
    p = job["payload"]
    rows = (
        tx.connection.execute(
            text("""SELECT i.item_key,i.details_json,j.state,j.checkpoint_json,j.error_json,j.updated_at
        FROM job_items i JOIN jobs j ON j.job_id=substr(i.item_key,7)
        WHERE i.job_id=:j AND i.item_key BETWEEN 'child:' AND 'child;'
        AND (:after='' OR (j.created_at,i.item_key)<(
            SELECT a.created_at,:after FROM jobs a WHERE a.job_id=substr(:after,7)))
        ORDER BY j.created_at DESC,i.item_key DESC LIMIT :n"""),
            dict(j=identity, after=after, n=limit + 1),
        )
        .mappings()
        .all()
    )
    children = [
        json.loads(r["details_json"])
        | dict(
            state=r["state"], updated_at=r["updated_at"],
            progress=json.loads(r["checkpoint_json"] or "{}"),
            error=json.loads(r["error_json"] or "null"),
        )
        for r in rows[:limit]
    ]
    permit = paused_permit.current(tx, c.store.epoch(tx))
    selective = bool(permit and permit["root"] == identity and paused_permit.eligible(c.jobs, tx, permit))
    summary_state = job["state"]
    if summary_state in {"QUEUED", "RUNNING"}:
        if job["checkpoint"].get("phase") == "AWAITING_REVIEW":
            summary_state = "AWAITING_REVIEW"
        else:
            summary_state = "PAUSED" if c.jobs.background_paused(tx) and not selective else "RUNNING"
    return dict(
        operation_id=identity,
        auto_publish=p.get("auto_publish", False),
        name=p["name"],
        library_id=p["library_id"],
        members=p["context"]["members"],
        summary=collection_progress(
            tx.connection, identity, job["checkpoint"], job["created_at"],
            summary_state,
        ),
        state=job["state"],
        error=job["error"],
        progress={k: v for k, v in job["checkpoint"].items() if k != "delta_ids"},
        worker_online=c.store.worker_online(),
        background_paused=c.jobs.background_paused(tx),
        paused_execution=permit["stage"] if selective else None,
        in_flight=job["state"] == "RUNNING" or bool(tx.connection.exec_driver_sql(
            """SELECT 1 FROM jobs WHERE state='RUNNING'
               AND job_id IN (SELECT value FROM json_each(?)) LIMIT 1""",
            (json.dumps(job["checkpoint"].get("waiting_job_ids", [])),),
        ).first()),
        children=children,
        next_after=rows[limit - 1]["item_key"] if len(rows) > limit else None,
    )


def _prioritize_gap(tx, payload, cp):
    """Rotate the unvisited interval once. The normal planner validates both intervals."""
    if (cp["phase"] != "PLAN" or "gap_ordered" in cp or cp.get("prefix_end")
            or cp.get("page_effects") or cp.get("interrupted_page") or cp.get("waiting_job_ids")):
        return
    cp["gap_ordered"] = True
    profiles = json.dumps([member["profile_id"] for member in payload["context"]["members"]])
    first = tx.connection.exec_driver_sql("""
        SELECT f.asset_id FROM asset_files f JOIN assets a USING(asset_id)
        JOIN asset_visibility v USING(asset_id)
        WHERE f.library_id=? AND f.asset_id>? AND f.status='AVAILABLE' AND a.retired_at IS NULL
          AND v.hidden=0 AND EXISTS (SELECT 1 FROM json_each(?) m WHERE NOT EXISTS (
              SELECT 1 FROM tag_prediction_assignments x WHERE x.profile_id=m.value
              AND x.asset_id=f.asset_id AND x.state='READY'))
        ORDER BY f.asset_id LIMIT 1
    """, (payload["library_id"], cp["cursor"], profiles)).scalar()
    if first:
        before = tx.connection.exec_driver_sql(
            "SELECT max(asset_id) FROM asset_files WHERE library_id=? AND asset_id<? AND asset_id>?",
            (payload["library_id"], first, cp["cursor"]),
        ).scalar()
        # Preserve normal batching when the gap already falls in the first page.
        prefix_page = tx.connection.exec_driver_sql(
            "SELECT DISTINCT asset_id FROM asset_files WHERE library_id=? AND asset_id>? AND asset_id<? "
            "ORDER BY asset_id LIMIT 1 OFFSET ?", (payload["library_id"], cp["cursor"], first, PAGE_SIZE - 1),
        ).first()
        if before and prefix_page:
            cp["deferred_start"], cp["deferred_end"] = cp["cursor"], before
            cp["cursor"] = before
            cp.pop("page_retries", None)


def _initial(c, tx, job):
    if job.get("retry_of"):
        return _legacy_checkpoint(c, tx, job)
    p = job["payload"]
    names = {
        m["source_id"]: c.tags.sources.get(tx, m["source_id"])["model_family_key"]
        for m in p["context"]["members"]
    }
    return dict(
        phase="PLAN",
        cursor="",
        assets=0,
        available_only=True,
        initial_ready_estimate={
            m["source_id"]: tx.connection.exec_driver_sql(
                """SELECT count(*) FROM tag_prediction_assignments x WHERE x.profile_id=? AND x.state='READY'
                   AND EXISTS (SELECT 1 FROM asset_files f JOIN assets a USING(asset_id)
                               WHERE f.library_id=? AND f.asset_id=x.asset_id AND a.retired_at IS NULL
                               AND f.status='AVAILABLE')""",
                (m["profile_id"], p["library_id"]),
            ).scalar_one() for m in p["context"]["members"]
        },
        scope_assets=tx.connection.exec_driver_sql(
            "SELECT count(DISTINCT f.asset_id) FROM asset_files f JOIN assets a USING(asset_id) "
            "WHERE f.library_id=? AND a.retired_at IS NULL AND f.status='AVAILABLE'", (p["library_id"],)
        ).scalar_one(),
        recipes={},
        names=names,
        recipe_checked=[],
        totals={s: {} for s in names},
        verify={},
        epoch=uid(),
        waiting_job_ids=[],
        errors=[],
    )


def _versions(c, tx, p, cp):
    require(c.ingest_tagging.matches(tx, p["context"]), "SOURCE_CONTEXT_STALE")
    c.scoped_ingest.guard_auto_off(tx)
    lib = c.assets.library(tx, p["library_id"])
    require(
        lib["enabled"]
        and not lib["retired_at"]
        and lib["revision"] == p["library_revision"]
        and same_catalog(c.store, tx, p["library_id"], p["catalog"], p.get("catalog_scope")),
        "SELECTION_STALE",
    )
    pointer = c.tags.sources.pointer(tx)["projection_id"]
    previous = cp.get("projection", p["projection"])
    taxonomy = cp.get("taxonomy", p["taxonomy"])
    revision = c.store.revision(tx, "taxonomy")
    if pointer != previous or revision != taxonomy:
        require(
            cp["phase"] == "PLAN" and not cp.get("stage_id") and not cp.get("approval")
            and p.get("catalog_scope")
            and automatic_projection_chain(tx, p["context"], previous, taxonomy, pointer, revision),
            "SOURCE_CONTEXT_STALE",
        )
        cp.update(projection=pointer, taxonomy=revision, historical_gaps=0)
        build = tx.connection.exec_driver_sql(
            "SELECT build_id FROM tag_source_builds WHERE projection_id=?", (pointer,)
        ).scalar_one()
        owner = c.source_sets.pub
        frozen = owner.frozen_input(tx, owner.build(tx, build))
        published = {row["prediction_id"] for source in frozen["sources"] for row in source["outputs"]}
        refs = tx.connection.exec_driver_sql(
            """SELECT x.prediction_id FROM job_items i JOIN tag_run_prediction_refs x
               ON x.run_id=json_extract(i.details_json,'$.run_id') WHERE i.job_id=? AND i.item_key BETWEEN 'child:' AND 'child;'""",
            (cp.get("operation_id"),),
        ).scalars()
        cp["published_run_pairs"] = sum(ref in published for ref in refs)
    return dict(
        library_id=p["library_id"],
        library_revision=lib["revision"],
        context=p["context"],
        sources=list(cp["names"]),
        recipes=cp["recipes"],
        projection=dict(
            tx.connection.exec_driver_sql(
                """SELECT projection_id,prediction_revision
            FROM tag_projections WHERE projection_id=?""",
                (pointer,),
            )
            .mappings()
            .one()
        ),
        revisions=dict(tx.connection.exec_driver_sql("SELECT name,value FROM revisions").all()),
    )


def _same_plan_snapshot(p, before, after):
    if before == after:
        return True
    if not p.get("catalog_scope"):
        return False
    prior, latest = before["revisions"], after["revisions"]
    added = latest["catalog"] - prior["catalog"]
    if added <= 0:
        return False

    # _versions has already proved the catalog delta belongs to other libraries.
    def without_append(snapshot):
        return snapshot | {
            "revisions": {
                key: value
                for key, value in snapshot["revisions"].items()
                if key not in {"catalog", "catalog_append", "sidebar_visible"}
            }
        }

    return without_append(before) == without_append(after)


def run(c, job, stopping):
    jid, token, p = job["job_id"], job["lease_token"], job["payload"]

    def guard(tx):
        current = c.jobs.guard(tx, jid, token)
        require(not current["cancel_requested"], "TASK_CANCELLED")

    def save(tx, cp, *, page_committed=False):
        guard(tx)
        c.jobs.checkpoint(tx, jid, token, cp)
        c.jobs.yield_claim(tx, jid, token, page_committed=page_committed)

    def finish(tx, cp, state, reason=None):
        c.jobs.checkpoint(tx, jid, token, cp)
        c.jobs.finish(
            tx, jid, token, state, {"code": reason, "message": "请查看本次精准补标签回执"} if reason else None
        )

    def stage_withdrawn(tx, cp):
        if cp.get("stage_id") and tx.connection.exec_driver_sql(
            "DELETE FROM app_state WHERE name=? AND value=?", ("tag-stage-return:"+jid, cp["stage_id"])
        ).rowcount:
            require(cp["scan_checkpoint"].get("projection", p["projection"]) == c.tags.sources.pointer(tx)["projection_id"], "SOURCE_CONTEXT_STALE")
            _leave_stage(cp)
            save(tx, cp)
            return True
        return False

    def read_page(snapshot):
        plan = _preview_page(c, p["library_id"], cp, snapshot)
        if plan.get("reason") == "SNAPSHOT_CHANGED" and p.get("catalog_scope"):
            with c.store.read() as tx:
                latest = _versions(c, tx, p, cp)
            if _same_plan_snapshot(p, snapshot, latest) or (
                cp["phase"] == "PLAN" and latest["projection"] != snapshot["projection"]
            ):
                snapshot = latest
                plan = _preview_page(c, p["library_id"], cp, snapshot)
        if _over_budget(plan):
            retries = cp.get("page_retries", 0)
            with c.store.write() as tx:
                guard(tx)
                latest = _versions(c, tx, p, cp)
                require(
                    latest == snapshot or _same_plan_snapshot(p, snapshot, latest),
                    "SELECTION_STALE",
                )
                if retries >= MAX_PAGE_RETRIES:
                    reason = ("BYTE_BUDGET" if any(r["reason"] == "BYTE_BUDGET" for r in plan.get("pairs", ()))
                              else "TIME_BUDGET")
                    cp.update(phase="PARTIAL", errors=list(dict.fromkeys(cp["errors"] + [reason])))
                    finish(tx, cp, "PARTIAL", reason)
                else:
                    cp["page_retries"] = retries + 1
                    save(tx, cp)
            return None
        require("snapshot" in plan, plan.get("reason", "SELECTION_STALE"))
        return plan

    def child(tx, r):
        guard(tx)
        data = {k: r[k] for k in ("job_id", "source_id", "run_id", "dispatched", "build_id") if k in r}
        c.jobs.item(tx, jid, token, "child:" + r["job_id"], "SUCCEEDED", details=data)
        durable = c.jobs.get(tx, jid)["checkpoint"]
        if "build_id" in r:
            durable.update(phase="PUBLISHING", waiting_job_ids=[r["job_id"]], publication_job=r["job_id"])
            c.jobs.checkpoint(tx, jid, token, durable)
        elif durable.get("interrupted_page"):
            t = durable["totals"][r["source_id"]]
            t["dispatched"] = t.get("dispatched", 0) + r["dispatched"]
            if durable.get("prefix_end"):
                for key in ("unknown", "skipped"):
                    t[key] = max(0, t.get(key, 0) - r["dispatched"])
            durable["waiting_job_ids"].append(r["job_id"])
            c.jobs.checkpoint(tx, jid, token, durable)

    def linked(tx, sid, aid):
        guard(tx)
        durable = c.jobs.get(tx, jid)["checkpoint"]
        t = durable["totals"][sid]
        t["linked"] = t.get("linked", 0) + 1
        durable.setdefault("page_effects", []).append([sid, aid])
        c.jobs.checkpoint(tx, jid, token, durable)

    def settle_predictions(tx, cp):
        for child_id in cp["waiting_job_ids"]:
            child_job = c.jobs.get(tx, child_id)
            if child_job["kind"] == "workflows.tags.predict":
                row = c.taggers.run_record(tx, child_job["payload"]["run_id"])
                sid = next(
                    m["source_id"] for m in p["context"]["members"] if m["profile_id"] == row["profile_id"]
                )
                counts = c.jobs.item_counts(tx, child_id)
                if cp.get("interrupted_page"):
                    require(row["job_id"] == child_id, "JOB_SUPERSEDED")
                    frozen = json.loads(row["manifest_json"])
                    require(
                        frozen.get("manual_missing", {}).get("library_id") == p["library_id"],
                        "SELECTION_STALE",
                    )
                    for asset in frozen["assets"]:
                        if c.jobs.item_state(tx, child_id, asset["asset_id"]) == "SUCCEEDED":
                            cp.setdefault("page_effects", []).append([sid, asset["asset_id"]])
                total = Counter(cp["totals"][sid])
                if child_job["state"] in {"FAILED", "PARTIAL"}:
                    code = (child_job["error"] or {}).get("code", "TAG_ITEMS_FAILED")
                    cp["errors"] = list(dict.fromkeys(cp["errors"] + [code]))[:24]
                total.update(predicted=counts.get("SUCCEEDED", 0), prediction_failed=counts.get("FAILED", 0))
                cp["totals"][sid] = dict(total)
        cp["waiting_job_ids"] = []

    cp = job["checkpoint"]
    try:
        with c.store.write() as tx:
            guard(tx)
            cp = cp or _initial(c, tx, job)
            cp["operation_id"] = jid
            if stopping.is_set():
                c.jobs.yield_claim(tx, jid, token)
                return
            if stage_withdrawn(tx, cp):
                return
            if cp["phase"] == "PUBLISHING":
                publication = c.jobs.get(tx, cp["waiting_job_ids"][0])
                cp["waiting_job_ids"] = []
                if publication["state"] != "SUCCEEDED":
                    cp.update(
                        phase="REVIEW_FAILED",
                        publish_error=publication["error"] or {"code": publication["state"]},
                    )
                    save(tx, cp)
                    return
                # Rebind only to the generation actually published by this child.
                projection = publication["checkpoint"]["projection_id"]
                if cp.get("stage_id"):
                    header = c.source_sets.pub.projection_header(tx, projection)
                    baseline = dict(projection=projection, taxonomy=header["taxonomy_revision"])
                    resumed = dict(cp)
                    _leave_stage(resumed)
                    resumed.update(baseline)
                    _versions(c, tx, p, resumed)
                    baseline.update(projection=resumed["projection"], taxonomy=resumed["taxonomy"])
                    cp["last_stage_approval"] = cp["approval"]
                    cp["last_stage_review"] = cp["review"]
                    cp["published_run_pairs"] = cp["review"]["stage_scope"]["included_run_pairs"]
                    cp["last_stage_build"] = {"job_id":publication["job_id"], "queued_at":publication["created_at"],
                                              "finished_at":publication["updated_at"], "projection":projection}
                    _leave_stage(cp)
                    cp.update(**baseline, historical_gaps=0)
                    save(tx, cp)
                    return
                header = c.source_sets.pub.projection_header(tx, projection)
                cp.update(
                    phase="CONFIRM_COVERAGE",
                    cursor="",
                    verify={},
                    epoch=uid(),
                    verification_snapshot=None,
                    projection=projection,
                    taxonomy=header["taxonomy_revision"],
                )
            settle_predictions(tx, cp)
            stage = tx.connection.exec_driver_sql("SELECT value FROM app_state WHERE name=?",
                                                ("tag-stage-request:" + jid,)).scalar()
            if stage and cp["phase"] in {"PLAN", "VERIFY"} and not cp.get("interrupted_page"):
                cp.pop("stage_notice", None)
                cp["scan_checkpoint"] = {k: cp[k] for k in ("phase", "cursor", "verify", "epoch", "projection", "taxonomy") if k in cp}
                cp.update(phase="REVIEW", stage_id=stage, verification_snapshot=None, stage_started_at=now())
                tx.connection.exec_driver_sql("DELETE FROM app_state WHERE name=?", ("tag-stage-request:" + jid,))
                c.jobs.checkpoint(tx, jid, token, cp)
            snapshot = _versions(c, tx, p, cp)
            first = (cp["phase"] == "PLAN" and p.get("auto_publish") and cp.get("available_only")
                     and "gap_ordered" not in cp and not cp["assets"] and not cp.get("cursor"))
            if not first:
                _prioritize_gap(tx, p, cp)
            if cp.pop("interrupted_page", False):
                require(cp["phase"] == "PLAN", "SELECTION_STALE")
                cp["recovered_pages"] = cp.get("recovered_pages", 0) + 1
            phase = cp["phase"]
            if phase in {"VERIFY", "CONFIRM_COVERAGE", "REVIEW", "SUBMIT"}:
                previous = cp.get("verification_snapshot")
                if previous and cp.get("stage_id") and _stage_snapshot(previous) == _stage_snapshot(snapshot):
                    previous = snapshot
                if previous and previous != snapshot:
                    require(_same_plan_snapshot(p, previous, snapshot), "SELECTION_STALE")
                    if phase == "SUBMIT":
                        cp.update(phase="REVIEW", verification_snapshot=snapshot)
                        cp.pop("approval", None)
                        cp.pop("review", None)
                        save(tx, cp)
                        return
                cp["verification_snapshot"] = snapshot
            if phase in {"PLAN", "VERIFY", "CONFIRM_COVERAGE"}:
                c.jobs.checkpoint(tx, jid, token, cp)
        if phase in {"PLAN", "VERIFY", "CONFIRM_COVERAGE"}:
            recheck = phase != "PLAN" and "delta_ids" in cp and cp.get("delta_epoch") != cp["epoch"]
            if first or recheck:
                # Never decode the previous build under the writer lock. Repeat
                # the membership check after inference and after publication.
                with c.store.read() as tx:
                    try:
                        ids = _delta_assets(c, tx, snapshot, cp["scope_assets"], cp.get("delta_ids", ()))
                    except (PVIError, ValueError, KeyError, TypeError):
                        ids = None
                with c.store.write() as tx:
                    guard(tx)
                    latest = _versions(c, tx, p, cp)
                    if first and latest != snapshot:
                        save(tx, cp)
                        return
                    require(_same_plan_snapshot(p, snapshot, latest), "SELECTION_STALE")
                    if ids is None:
                        cp.pop("delta_ids", None)
                        cp.pop("reused_assets", None)
                        if first:
                            _prioritize_gap(tx, p, cp)
                    else:
                        reused = cp["scope_assets"] - len(ids)
                        cp.update(delta_ids=ids, gap_ordered=True, reused_assets=reused)
                        if first:
                            cp["assets"] = reused
                            for total in cp["totals"].values():
                                total.update(ready=reused, skipped=reused)
                        if not first or not ids:
                            cp["delta_epoch"] = cp["epoch"]
                            cp["verify"] = {sid: {"COVERED": reused} for sid in cp["names"]}
                        if not ids:
                            cp.update(phase="COVERED", no_work=True, verification_snapshot=snapshot)
                            finish(tx, cp, "SUCCEEDED")
                            return
                    c.jobs.checkpoint(tx, jid, token, cp)
            plan = read_page(snapshot)
            if plan is None:
                return
            if phase == "PLAN":
                snapshot = plan["snapshot"]
                if cp.get("prefix_end"):
                    plan = plan | {
                        "pairs": [pair for pair in plan["pairs"] if pair["reason"] == "CANCELLED_RUN_PENDING"]
                    }
                # Resolve target recipes only for unassigned/unknown recipe candidates.
                unresolved = {r["source_id"] for r in plan["pairs"] if r["reason"] == "RECIPE_UNKNOWN"}
                changed = False
                for m in p["context"]["members"]:
                    sid = m["source_id"]
                    if sid not in unresolved or sid in cp["recipes"] or sid in cp.get("recipe_checked", []) \
                            or sid in cp.get("model_preflight_errors", {}):
                        continue
                    cp.setdefault("recipe_checked", []).append(sid)
                    with c.store.read() as tx:
                        manifest = c.taggers.manifest(tx, m["fingerprint"])
                    try:
                        target = recipe_target(
                            c.tagging.check_admission(manifest, stopping=stopping), m["fingerprint"]
                        )
                        rid = target["recipe_id"]
                        if rid:
                            with c.store.read() as tx:
                                c.taggers.execution_recipe(tx, rid, m["fingerprint"])
                            cp["recipes"][sid] = rid
                            changed = True
                    except PVIError as exc:
                        if stopping.is_set():
                            break
                        cp.setdefault("model_preflight_errors", {})[sid] = {"code": exc.code, **{
                            key: exc.details[key] for key in ("reason_code", "probe_attempts", "probe_ms")
                            if key in exc.details
                        }}
                if changed:
                    snapshot = snapshot | {"recipes": dict(cp["recipes"])}
                    plan = read_page(snapshot)
                    if plan is None:
                        return
                # Re-plan from the last durable cursor. A successful child or link
                # already accounted for by this page must not also count as pre-existing.
                credited = {tuple(pair) for pair in cp.get("page_effects", ())}
                if credited:
                    pending = []
                    for pair in plan["pairs"]:
                        if (pair["source_id"], pair["asset_id"]) not in credited:
                            pending.append(pair)
                        else:
                            require(pair["state"] == "READY", "RESULT_CHANGED")
                    plan = plan | {"pairs": pending}
                cp.pop("page_retries", None)
                with c.store.write() as tx:
                    guard(tx)
                    latest = _versions(c, tx, p, cp)
                    if snapshot["projection"] != latest["projection"]:
                        save(tx, cp)
                        return
                    require(_same_plan_snapshot(p, snapshot, latest), "SELECTION_STALE")
                    c.jobs.checkpoint(tx, jid, token, cp | {"interrupted_page": True})
                reports, _, _, cursor = execute_page(
                    c,
                    p["library_id"],
                    list(cp["names"]),
                    plan | ({"catalog_scope": p["catalog_scope"]} if "catalog_scope" in p else {}),
                    on_link=linked,
                    on_queue=child,
                    stopping=stopping,
                    blocked_sources=cp.get("model_preflight_errors"),
                )
                if stopping.is_set():
                    # The callbacks already journaled committed effects. Admission
                    # may have been interrupted between sources, so do not advance.
                    with c.store.write() as tx:
                        guard(tx)
                        c.jobs.yield_claim(tx, jid, token)
                    return
                if any(r.get("remaining_asset_ids") for r in reports.values()):
                    # Admission changed to CPU. Keep callback receipts and replay the
                    # uncommitted window with normal pages after the children settle.
                    with c.store.write() as tx:
                        durable = c.jobs.get(tx, jid)["checkpoint"]
                        durable["small_jobs"] = True
                        save(tx, durable)
                    return
                for sid, r in reports.items():
                    if (probe := r.get("preflight")) is not None:
                        if "code" in probe:
                            cp.setdefault("model_preflight_errors", {})[sid] = probe
                        cp.setdefault("model_preflight", {})[sid] = probe
                    counter = Counter(cp["totals"][sid])
                    if cp.get("prefix_end"):
                        for key in ("unknown", "skipped"):
                            counter[key] = max(0, counter[key] - r["dispatched"])
                    counter.update(
                        linked=len(r["linked"]),
                        dispatched=r["dispatched"],
                        ready=r["planned"].get("READY", 0),
                        skipped=len(r["skipped"]),
                        unknown=r["unknown"],
                        excluded=r["planned"].get("EXCLUDED", 0),
                        failed=len(r["failed"]),
                        in_flight=r["planned"].get("IN_FLIGHT", 0),
                    )
                    cp["totals"][sid] = dict(counter)
                    reasons = list(r["failed"].values()) + [
                        v["reason"]
                        for v in r["skipped"]
                        if v["reason"] not in ("READY", "VERIFIED_REGISTERED_BYTES")
                    ]
                    if r.get("source_error"):
                        reasons.append(r["source_error"])
                        cp["totals"][sid]["failed"] += r["planned"].get("MISSING", 0)
                    cp["errors"] = list(dict.fromkeys(cp["errors"] + reasons))[:24]
                    if r["job_id"]:
                        cp["waiting_job_ids"].append(r["job_id"])
                if not cp.get("prefix_end"):
                    cp["assets"] += plan["asset_count"]
                    cp["historical_gaps"] = cp.get("historical_gaps", 0) + sum(
                        pair["state"] == "READY" and pair.get("publication") == "GAP"
                        for pair in plan["pairs"]
                    )
                cp["cursor"] = cursor or ""
                cp.pop("execution_retries", None)
                if credited:
                    boundary = cursor or cp.get("prefix_end")
                    remaining = [pair for pair in cp.pop("page_effects") if boundary and pair[1] > boundary]
                    if remaining:
                        cp["page_effects"] = remaining
                if not cursor and cp.get("prefix_end"):
                    cp["cursor"] = cp.pop("prefix_end")
                    if not any(t.get("unknown") for t in cp["totals"].values()):
                        cp["errors"] = [code for code in cp["errors"] if code != "RECIPE_UNKNOWN"]
                elif not cursor and "deferred_end" in cp:
                    cp["cursor"] = cp.pop("deferred_start")
                    cp["plan_through"] = cp.pop("deferred_end")
                elif not cursor:
                    cp.pop("plan_through", None)
                    cp["phase"] = "VERIFY"
                with c.store.write() as tx:
                    save(tx, cp, page_committed=True)
                return
            cp.pop("page_retries", None)
            gaps = [r for r in plan["pairs"] if r["state"] == "READY" and r["publication"] == "GAP"]
            for r in plan["pairs"]:
                key = r["publication"] if r["state"] == "READY" else r["state"]
                counts = cp["verify"].setdefault(r["source_id"], {})
                counts[key] = counts.get(key, 0) + 1
            with c.store.write() as tx:
                guard(tx)
                require(_same_plan_snapshot(p, snapshot, _versions(c, tx, p, cp)), "SELECTION_STALE")
                if gaps:
                    data = [[r["asset_id"], r["sha256"], r["source_id"]] for r in gaps]
                    c.jobs.item(
                        tx,
                        jid,
                        token,
                        "gap:" + cp["cursor"],
                        "SUCCEEDED",
                        details={"rows": data, "epoch": cp["epoch"]},
                    )
                cp["cursor"] = plan["next_after"] or ""
                if plan["next_after"]:
                    save(tx, cp, page_committed=True)
                    return
                covered = sum(v.get("COVERED", 0) for v in cp["verify"].values())
                total = cp["assets"] * len(cp["names"])
                if covered == total:
                    cp["phase"] = "COVERED" if total else "NO_WORK"
                    cp["no_work"] = not cp.get("publication_job") and not any(
                        t.get("linked") or t.get("dispatched") for t in cp["totals"].values()
                    )
                    finish(tx, cp, "SUCCEEDED")
                elif phase == "VERIFY" and any(v.get("GAP") for v in cp["verify"].values()):
                    cp["phase"] = "REVIEW"
                    save(tx, cp)
                else:
                    cp["phase"] = "PARTIAL"
                    finish(tx, cp, "PARTIAL")
            return
        require(phase in {"REVIEW", "SUBMIT"}, "HANDLER_UNAVAILABLE")
        gaps = []
        after = "gap"
        while not cp.get("stage_id"):
            with c.store.read() as tx:
                guard(tx)
                rows = tx.connection.exec_driver_sql(
                    """
                    SELECT item_key,details_json FROM job_items WHERE job_id=? AND item_key>?
                    AND item_key BETWEEN 'gap:' AND 'gap;' AND json_extract(details_json,'$.epoch')=?
                    ORDER BY item_key LIMIT 64
                """,
                    (jid, after, cp["epoch"]),
                ).all()
            for key, data in rows:
                gaps.extend(
                    dict(asset_id=aid, sha256=digest, source_id=sid)
                    for aid, digest, sid in json.loads(data)["rows"]
                )
            if len(rows) < 64:
                break
            after = rows[-1][0]
        result = review_gaps(
            c,
            p["library_id"],
            list(cp["names"]),
            {"snapshot": snapshot},
            gaps,
            cp["recipes"],
            cp.get("approval") if phase == "SUBMIT" else None,
            {},
            on_queue=child,
            auto_publish=bool(p.get("auto_publish") and not cp.get("stage_id") and phase == "REVIEW"),
            **({"stage": {"operation": jid, "id": cp["stage_id"]}} if cp.get("stage_id") else {}),
        )
        with c.store.write() as tx:
            guard(tx)
            if stage_withdrawn(tx, cp):
                return
            if result["state"] == "STAGE_UNVERIFIED":
                cp.update(phase="REVIEW_FAILED", publish_error={"code":result["reason"], "scope":result["stage_scope"]})
            elif result["state"] == "STAGE_COVERED":
                _versions(c, tx, p, cp)
                _leave_stage(cp)
                cp["stage_notice"] = "已保存结果已由当前索引覆盖"
            elif result["state"] == "AWAITING_REVIEW":
                cp.update(phase="AWAITING_REVIEW", review=result)
                if result.get("auto_verified"):
                    cp.update(phase="SUBMIT", approval=result["review"])
                if cp.get("stage_id"):
                    cp["stage_wait_started_at"] = now()
            elif result["state"] == "PUBLISHING":
                cp.update(
                    phase="PUBLISHING", waiting_job_ids=[result["job_id"]], publication_job=result["job_id"]
                )
            elif cp.get("stage_id"):
                cp.update(phase="REVIEW_FAILED", publish_error={"code":"PUBLICATION_BUSY"})
            else:
                cp.update(
                    phase="VERIFY",
                    cursor="",
                    epoch=uid(),
                    verification_snapshot=None,
                    verify={},
                    waiting_job_ids=[result["blocking_job_id"]],
                )
            save(tx, cp)
    except Exception as exc:
        code = getattr(exc, "code", None) or "OPERATION_FAILED"
        if code == "LEASE_LOST":
            raise
        with c.store.write() as tx:
            current = c.jobs.guard(tx, jid, token)
            if current["cancel_requested"]:
                c.jobs.cancel_tag_children(tx, jid)
                c.jobs.finish(tx, jid, token, "CANCELLED")
            elif current["checkpoint"].get("interrupted_page") and stopping.is_set():
                c.jobs.yield_claim(tx, jid, token)
            elif (
                current["checkpoint"].get("interrupted_page")
                and (code == "DATABASE_BUSY" or isinstance(exc, InterruptedError))
                and current["checkpoint"].get("execution_retries", 0) < MAX_PAGE_RETRIES
            ):
                durable = current["checkpoint"]
                durable["execution_retries"] = durable.get("execution_retries", 0) + 1
                save(tx, durable)
            elif cp.get("phase") == "SUBMIT" and current["checkpoint"].get("phase") == "PUBLISHING":
                save(tx, current["checkpoint"])
            elif cp.get("stage_id") or cp.get("phase") in {"REVIEW", "SUBMIT"}:
                if cp.get("stage_id"):
                    cp.pop("approval", None)
                    cp.pop("review", None)
                    tx.connection.exec_driver_sql("DELETE FROM app_state WHERE name=? AND value=?",
                                                  ("tag-stage-request:"+jid, cp["stage_id"]))
                cp.update(phase="REVIEW_FAILED", publish_error={"code": code})
                save(tx, cp)
            else:
                if current["checkpoint"].get("interrupted_page"):
                    cp = current["checkpoint"]
                cp.update(phase="PARTIAL", errors=list(dict.fromkeys(cp.get("errors", []) + [code])))
                c.jobs.cancel_tag_children(tx, jid)
                finish(tx, cp, "PARTIAL", code)
