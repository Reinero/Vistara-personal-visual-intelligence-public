"""One registered collection, one active source, one bounded prediction run."""

from collections import Counter
from pathlib import Path

from sqlalchemy import text

from pvi_core.assets.source_io import source_binding_stamp
from pvi_core.kernel.execution_recipes import CPU_FALLBACK_MAX_IMAGES
from pvi_core.kernel.tag_types import checked, checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.workflows.collection_task_plan import preview


def recipe_target(plan, fingerprint):
    require(plan and plan.get("admitted") and plan.get("selected_device"), "MODEL_EXECUTION_RECIPE_REQUIRED")
    device = plan["selected_device"]
    recipe = plan.get("recipes", {}).get(device)
    return {"fingerprint": fingerprint, "device": device, "recipe_id": checksum(recipe) if recipe else None}


def check_context(owner, tx, guard, *, compute=True):
    owner.ingest.guard_auto_off(tx)
    require(owner.store.revision(tx) == guard["catalog_revision"], "SELECTION_STALE")
    library = owner.assets.library(tx, guard["library_id"])
    require(
        library["enabled"] and not library["retired_at"] and library["revision"] == guard["library_revision"],
        "SELECTION_STALE",
    )
    require(owner.matches(tx, guard["context"], compute), "SOURCE_CONTEXT_STALE")
    projection_id = tx.connection.execute(
        text("SELECT projection_id FROM tag_source_active WHERE singleton=1")
    ).scalar_one()
    require(
        projection_id == guard["projection_id"]
        and owner.store.revision(tx, "taxonomy") == guard["taxonomy_revision"],
        "SOURCE_CONTEXT_STALE",
    )


def asset_reason(tx, guard, asset, *, pending=False):
    """Recheck authoritative rows inside the submit or worker transaction."""
    row = (
        tx.connection.execute(
            text("""
        SELECT a.sha256, v.hidden, a.retired_at,
             EXISTS(SELECT 1 FROM asset_files f WHERE f.asset_id=a.asset_id
                    AND f.library_id=:lib AND f.status='AVAILABLE') AS member,
             EXISTS(SELECT 1 FROM tag_prediction_artifacts t WHERE t.asset_id=a.asset_id
                    AND t.fingerprint=:fp AND (:exact IS NULL OR t.execution_recipe_id IS NULL
                        OR t.execution_recipe_id=:exact OR t.asset_sha256!=:sha)) AS artifact,
             EXISTS(SELECT 1 FROM app_state WHERE name='tag-cleanup:'||a.asset_id) AS cleaned,
             x.state FROM assets a LEFT JOIN asset_visibility v USING(asset_id)
             LEFT JOIN tag_prediction_assignments x ON x.asset_id=a.asset_id AND x.profile_id=:profile
             WHERE a.asset_id=:aid
    """),
            dict(
                aid=asset["asset_id"],
                lib=guard["library_id"],
                fp=guard["target"]["fingerprint"],
                exact=(
                    guard["target"].get("recipe_id") if asset["asset_id"] in guard["exact_missing"] else None
                ),
                sha=asset["sha256"],
                profile=guard["profile_id"],
            ),
        )
        .mappings()
        .first()
    )
    if (
        not row
        or row["hidden"] != 0
        or row["retired_at"]
        or not row["member"]
        or row["sha256"] != asset["sha256"]
    ):
        return "ASSET_NOT_AVAILABLE"
    if pending is not None and (
        row["artifact"] or row["cleaned"] or row["state"] != ("PENDING" if pending else None)
    ):
        return "RESULT_CHANGED"
    return None


def dispatch_missing(c, library_id, source_id, *, plan=None, limit=8, on_queue=None, stopping=None):
    """Explicit internal command. A supplied preview nominates assets only."""
    owner = c.ingest_tagging
    if plan is None:
        plan = preview(c, library_id, sources=[source_id], limit=limit)
    require("snapshot" in plan, plan.get("reason") or "SELECTION_STALE")
    snap = plan["snapshot"]
    require(
        snap["library_id"] == library_id and snap["sources"] == [source_id] and len(plan["pairs"]) <= 128,
        "SELECTION_STALE",
    )
    context = snap["context"]
    member = next((m for m in context["members"] if m["source_id"] == source_id), None)
    require(member and context["mode"] == "SOURCE_SET", "SOURCE_CONTEXT_STALE")
    skipped = Counter()
    skipped_items = []

    def skip(aid, reason):
        skipped[reason] += 1
        skipped_items.append({"asset_id": aid, "reason": reason})

    candidates = {}
    exact_missing = []
    for row in plan["pairs"]:
        require(row["source_id"] == source_id, "SOURCE_CONTEXT_STALE")
        if row["state"] == "MISSING" and row["reason"] in {"NO_RESULT", "NO_EXACT_RECIPE"}:
            sha = row.get("sha256")
            require(isinstance(sha, str) and len(sha) == 64, "SELECTION_STALE")
            candidates[row["asset_id"]] = {"asset_id": row["asset_id"], "sha256": sha}
            if row["reason"] == "NO_EXACT_RECIPE":
                require(snap["recipes"].get(source_id), "MODEL_EXECUTION_RECIPE_REQUIRED")
                exact_missing.append(row["asset_id"])
        else:
            skip(row["asset_id"], row["state"] if row["state"] in {"READY", "REUSABLE"} else row["reason"])
    receipt = dict(
        library_id=library_id,
        source_id=source_id,
        job_id=None,
        run_id=None,
        dispatched=0,
        skipped=skipped,
        skipped_items=skipped_items,
        next_after=plan["next_after"],
        page_assets=plan["asset_count"],
        publication="NOT_REQUESTED",
    )
    guard = dict(
        library_id=library_id,
        profile_id=member["profile_id"],
        context=context,
        exact_missing=exact_missing,
        library_revision=snap["library_revision"],
        catalog_revision=snap["revisions"]["catalog"],
        projection_id=snap["projection"]["projection_id"],
        taxonomy_revision=snap["revisions"]["taxonomy"],
    )
    with c.store.read() as tx:
        check_context(owner, tx, guard)
        if not candidates:
            return receipt
        manifest = owner.vision.manifest(tx, member["fingerprint"])
        guard["target"] = {"fingerprint": member["fingerprint"], "recipe_id": snap["recipes"].get(source_id)}
        blocked = owner.protection.blocked(tx, list(candidates.values()))
        paths = {}
        for aid, asset in candidates.items():
            reason = "PROTECTED_EVALUATION_ASSET" if aid in blocked else asset_reason(tx, guard, asset)
            if reason:
                skip(aid, reason)
            elif len(paths) >= CPU_FALLBACK_MAX_IMAGES:
                skip(aid, "BATCH_LIMIT")
                receipt["next_after"] = next(reversed(paths))
                receipt.setdefault("remaining_asset_ids", []).append(aid)
            else:
                paths[aid] = [
                    f
                    for f in owner.assets.detail(tx, aid)["files"]
                    if f["library_id"] == library_id and f["enabled"] and f["status"] == "AVAILABLE"
                ]
    verified = {}
    originals = {}
    files = owner.assets.files
    for aid, copies in paths.items():
        reason = "ASSET_NOT_AVAILABLE"
        for entry in copies:
            path = Path(entry["normalized_path"])
            try:
                signature = source_binding_stamp(path)
                files.stream_source(
                    path,
                    Path(entry["root"]),
                    files.source_limit("tag"),
                    expected=candidates[aid]["sha256"],
                )
                require(signature == source_binding_stamp(path), "CHANGED_DURING_READ")
            except (OSError, PVIError) as exc:
                reason = getattr(exc, "code", "ASSET_NOT_AVAILABLE")
                continue
            verified[aid] = candidates[aid]
            originals[aid] = (path, signature)
            break
        else:
            skip(aid, reason)
    if not verified:
        return receipt
    candidates = verified
    owner.vision.verify(manifest)
    target = recipe_target(c.tagging.check_admission(manifest, stopping=stopping), member["fingerprint"])
    requested = snap["recipes"].get(source_id)
    require(not requested or requested == target["recipe_id"], "MODEL_EXECUTION_RECIPE_REQUIRED")
    guard["target"] = target
    with c.store.write() as tx:
        check_context(owner, tx, guard)
        blocked = owner.protection.blocked(tx, list(candidates.values()))
        active = set()
        for raw, digest in tx.connection.execute(
            text("""
            SELECT r.manifest_json,r.checksum FROM tag_prediction_runs r JOIN jobs j USING(job_id)
            WHERE r.profile_id=:pid AND j.state IN ('QUEUED','RUNNING')
        """),
            {"pid": member["profile_id"]},
        ):
            active.update(
                a["asset_id"] for a in checked(raw, digest)["assets"] if a["asset_id"] in candidates
            )
        assets = []
        for aid, asset in candidates.items():
            reason = (
                "PROTECTED_EVALUATION_ASSET"
                if aid in blocked
                else "ACTIVE_RUN"
                if aid in active
                else asset_reason(tx, guard, asset)
            )
            if reason:
                skip(aid, reason)
            else:
                assets.append(asset)
        if assets:
            guard["exact_missing"] = [a["asset_id"] for a in assets if a["asset_id"] in exact_missing]
            frozen = dict(
                purpose="PREDICT",
                profile_id=member["profile_id"],
                assets=assets,
                catalog_revision=guard["catalog_revision"],
                library_ids=[library_id],
                include_hidden=False,
                manual_missing=guard,
            )
            result = c.tagging.queue_frozen_selection(
                tx,
                "workflows.tags.predict",
                dict(profile_id=member["profile_id"], expected_catalog_revision=guard["catalog_revision"]),
                frozen,
            )
            # Device admission may outlive a filesystem change. Roll the run
            # and assignments back together if a verified input was replaced.
            for asset in assets:
                path, signature = originals[asset["asset_id"]]
                try:
                    current = signature == source_binding_stamp(path)
                except (OSError, PVIError):
                    current = False
                require(current, "FILE_CHANGED_SINCE_PREVIEW")
            receipt.update(job_id=result["job_id"], run_id=result["run_id"], dispatched=len(assets))
            if on_queue is not None:
                on_queue(tx, receipt)
    return receipt
