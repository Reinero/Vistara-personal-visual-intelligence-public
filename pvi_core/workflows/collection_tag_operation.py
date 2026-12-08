"""Durable, bounded collection-card tag operation. Read endpoints never advance work."""

import json
from collections import Counter

from sqlalchemy import text

from pvi_core.jobs import paused_permit
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError, uid
from pvi_core.workflows.collection_task_plan import preview
from pvi_core.workflows.manual_tag_completion import execute_page, review_gaps
from pvi_core.workflows.manual_tag_prediction import recipe_target

KIND = "workflows.tags.collection_complete"
PAGE_SIZE = 8
HELD = {"AWAITING_REVIEW", "REVIEW_FAILED"}


def _preview_page(c, library_id, cp, snapshot):
    kwargs = dict(
        sources=list(cp["names"]),
        recipes=cp["recipes"],
        limit=PAGE_SIZE,
        expected=snapshot,
        after=cp["cursor"],
    )
    plan = preview(c, library_id, time_ms=500, **kwargs)
    if plan.get("reason") == "TIME_BUDGET" or any(
        pair["reason"] == "VERIFY_BUDGET" for pair in plan.get("pairs", ())
    ):
        # Retry only a read-only page, before any business writes or GPU work.
        plan = preview(c, library_id, time_ms=1000, **kwargs)
    return plan


def accept(c, tx, library_id):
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
    job = c.jobs.submit_collection_tags(
        tx,
        dict(
            library_id=library_id,
            name=library["display_name"],
            context=context,
            catalog=c.store.revision(tx),
            library_revision=library["revision"],
            taxonomy=c.store.revision(tx, "taxonomy"),
            projection=c.tags.sources.pointer(tx)["projection_id"],
        ),
    )
    return {"operation_id": job["job_id"]}


def operation(c, tx, identity):
    job = c.jobs.get(tx, identity)
    require(job["kind"] == KIND, "JOB_NOT_FOUND", status=404)
    return job


def command(c, tx, identity, action, approval=None):
    job = operation(c, tx, identity)
    cp = job["checkpoint"]
    if action == "cancel":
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
            cp.update(phase="SUBMIT", approval=approval)
        else:
            p = job["payload"]
            require(
                c.ingest_tagging.matches(tx, p["context"]) and c.store.revision(tx) == p["catalog"],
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
            text("""SELECT i.item_key,i.details_json,j.state,j.checkpoint_json,j.error_json
        FROM job_items i JOIN jobs j ON j.job_id=substr(i.item_key,7)
        WHERE i.job_id=:j AND i.item_key BETWEEN 'child:' AND 'child;' AND i.item_key>:after
        ORDER BY i.item_key LIMIT :n"""),
            dict(j=identity, after=after, n=limit + 1),
        )
        .mappings()
        .all()
    )
    children = [
        json.loads(r["details_json"])
        | dict(
            state=r["state"],
            progress=json.loads(r["checkpoint_json"] or "{}"),
            error=json.loads(r["error_json"] or "null"),
        )
        for r in rows[:limit]
    ]
    permit = paused_permit.current(tx, c.store.epoch(tx))
    selective = bool(permit and permit["root"] == identity and paused_permit.eligible(c.jobs, tx, permit))
    return dict(
        operation_id=identity,
        name=p["name"],
        library_id=p["library_id"],
        members=p["context"]["members"],
        state=job["state"],
        error=job["error"],
        progress=job["checkpoint"],
        background_paused=c.jobs.background_paused(tx),
        paused_execution=permit["stage"] if selective else None,
        children=children,
        next_after=rows[limit - 1]["item_key"] if len(rows) > limit else None,
    )


def _initial(c, tx, job):
    p = job["payload"]
    names = {
        m["source_id"]: c.tags.sources.get(tx, m["source_id"])["model_family_key"]
        for m in p["context"]["members"]
    }
    return dict(
        phase="PLAN",
        cursor="",
        assets=0,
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
        and c.store.revision(tx) == p["catalog"],
        "SELECTION_STALE",
    )
    pointer = c.tags.sources.pointer(tx)["projection_id"]
    require(
        pointer == cp.get("projection", p["projection"])
        and c.store.revision(tx, "taxonomy") == cp.get("taxonomy", p["taxonomy"]),
        "SOURCE_CONTEXT_STALE",
    )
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


def run(c, job, stopping):
    jid, token, p = job["job_id"], job["lease_token"], job["payload"]

    def guard(tx):
        current = c.jobs.guard(tx, jid, token)
        require(not current["cancel_requested"], "TASK_CANCELLED")

    def save(tx, cp):
        guard(tx)
        c.jobs.checkpoint(tx, jid, token, cp)
        c.jobs.yield_claim(tx, jid, token)

    def finish(tx, cp, state, reason=None):
        c.jobs.checkpoint(tx, jid, token, cp)
        c.jobs.finish(
            tx, jid, token, state, {"code": reason, "message": "请查看本次精准补标签回执"} if reason else None
        )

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
            durable["waiting_job_ids"].append(r["job_id"])
            c.jobs.checkpoint(tx, jid, token, durable)

    def linked(tx, sid, aid):
        guard(tx)
        durable = c.jobs.get(tx, jid)["checkpoint"]
        t = durable["totals"][sid]
        t["linked"] = t.get("linked", 0) + 1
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
                total = Counter(cp["totals"][sid])
                total.update(predicted=counts.get("SUCCEEDED", 0), prediction_failed=counts.get("FAILED", 0))
                cp["totals"][sid] = dict(total)
        cp["waiting_job_ids"] = []

    cp = job["checkpoint"]
    try:
        with c.store.write() as tx:
            guard(tx)
            cp = cp or _initial(c, tx, job)
            if cp.pop("interrupted_page", False):
                # Page effects and child links are atomic. Never guess which remaining items ran.
                settle_predictions(tx, cp)
                cp["phase"] = "INTERRUPTED"
                c.jobs.cancel_tag_children(tx, jid)
                finish(tx, cp, "PARTIAL", "PAGE_INTERRUPTED")
                return
            if stopping.is_set():
                c.jobs.yield_claim(tx, jid, token)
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
            snapshot = _versions(c, tx, p, cp)
            settle_predictions(tx, cp)
            phase = cp["phase"]
            if phase in {"VERIFY", "CONFIRM_COVERAGE", "REVIEW", "SUBMIT"}:
                require(cp.get("verification_snapshot") in (None, snapshot), "SELECTION_STALE")
                cp["verification_snapshot"] = snapshot
            if phase == "PLAN":
                c.jobs.checkpoint(tx, jid, token, cp | {"interrupted_page": True})
        if phase in {"PLAN", "VERIFY", "CONFIRM_COVERAGE"}:
            plan = _preview_page(c, p["library_id"], cp, snapshot)
            require("snapshot" in plan, plan.get("reason", "SELECTION_STALE"))
            if phase == "PLAN":
                # Resolve target recipes only for unassigned/unknown recipe candidates.
                unresolved = {r["source_id"] for r in plan["pairs"] if r["reason"] == "RECIPE_UNKNOWN"}
                changed = False
                for m in p["context"]["members"]:
                    sid = m["source_id"]
                    if sid not in unresolved or sid in cp["recipes"] or sid in cp.get("recipe_checked", []):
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
                    except PVIError:
                        pass
                if changed:
                    snapshot = snapshot | {"recipes": dict(cp["recipes"])}
                    plan = _preview_page(c, p["library_id"], cp, snapshot)
                    require("snapshot" in plan, plan.get("reason", "SELECTION_STALE"))
                reports, _, _, cursor = execute_page(
                    c,
                    p["library_id"],
                    list(cp["names"]),
                    plan,
                    on_link=linked,
                    on_queue=child,
                    stopping=stopping,
                )
                for sid, r in reports.items():
                    counter = Counter(cp["totals"][sid])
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
                cp["assets"] += plan["asset_count"]
                cp["cursor"] = cursor or ""
                if not cursor:
                    cp["phase"] = "VERIFY"
                with c.store.write() as tx:
                    save(tx, cp)
                return
            gaps = [r for r in plan["pairs"] if r["state"] == "READY" and r["publication"] == "GAP"]
            for r in plan["pairs"]:
                key = r["publication"] if r["state"] == "READY" else r["state"]
                counts = cp["verify"].setdefault(r["source_id"], {})
                counts[key] = counts.get(key, 0) + 1
            with c.store.write() as tx:
                guard(tx)
                require(_versions(c, tx, p, cp) == snapshot, "SELECTION_STALE")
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
                    save(tx, cp)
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
        while True:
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
        )
        with c.store.write() as tx:
            guard(tx)
            if result["state"] == "AWAITING_REVIEW":
                cp.update(phase="AWAITING_REVIEW", review=result)
            elif result["state"] == "PUBLISHING":
                cp.update(
                    phase="PUBLISHING", waiting_job_ids=[result["job_id"]], publication_job=result["job_id"]
                )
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
            elif cp.get("phase") == "SUBMIT" and current["checkpoint"].get("phase") == "PUBLISHING":
                save(tx, current["checkpoint"])
            elif cp.get("phase") in {"REVIEW", "SUBMIT"}:
                cp.update(phase="REVIEW_FAILED", publish_error={"code": code})
                save(tx, cp)
            else:
                if current["checkpoint"].get("interrupted_page"):
                    cp = current["checkpoint"]
                cp.update(phase="PARTIAL", errors=list(dict.fromkeys(cp.get("errors", []) + [code])))
                c.jobs.cancel_tag_children(tx, jid)
                finish(tx, cp, "PARTIAL", code)
