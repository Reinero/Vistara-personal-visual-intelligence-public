"""One registered collection, one active source, one bounded prediction run."""

from collections import Counter
from pathlib import Path
from time import perf_counter

from sqlalchemy import text

from pvi_core.assets.source_io import source_binding_stamp
from pvi_core.kernel.execution_recipes import CPU_FALLBACK_MAX_IMAGES
from pvi_core.kernel.tag_types import checked, checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.workflows.cancelled_tag_runs import RECOVERY_KEY, cancelled_owners
from pvi_core.workflows.collection_task_plan import preview
from pvi_core.workflows.tagging import active_prediction_assets

GPU_JOB_MAX_IMAGES = 96


def recipe_target(plan, fingerprint):
    require(plan and plan.get("admitted") and plan.get("selected_device"), "MODEL_EXECUTION_RECIPE_REQUIRED")
    device = plan["selected_device"]
    recipe = plan.get("recipes", {}).get(device)
    return {"fingerprint": fingerprint, "device": device, "recipe_id": checksum(recipe) if recipe else None}


def catalog_scope(store, tx, library_id, catalog=None):
    if catalog is None:
        catalog = store.revision(tx)
    key = "catalog-files:" + library_id
    counts = dict(
        tx.connection.exec_driver_sql(
            "SELECT name,CAST(value AS INTEGER) FROM app_state WHERE name IN ('catalog-files:all',?)", (key,)
        ).all()
    )
    return {"unscoped": catalog - counts.get("catalog-files:all", 0), "local": counts.get(key, 0)}


def same_catalog(store, tx, library_id, expected, scope=None):
    catalog = store.revision(tx)
    return catalog == expected or (
        scope is not None and catalog_scope(store, tx, library_id, catalog) == scope
    )


def automatic_projection_chain(tx, context, previous, taxonomy, current, revision):
    """Prove each intervening taxonomy bump was only an automatic index commit."""
    if not previous or not current or revision <= taxonomy:
        return False
    source = context["source_set_id"]
    while revision > taxonomy:
        row = tx.connection.exec_driver_sql(
            """
            SELECT b.input_json,b.checksum FROM tag_projections p
            JOIN tag_source_builds b USING(projection_id) JOIN jobs j USING(job_id)
            WHERE p.projection_id=? AND p.taxonomy_revision=? AND p.source_set_id=?
              AND b.state='SUCCEEDED' AND j.state='SUCCEEDED'
              AND j.kind='workflows.tags.source_set_build'
              AND json_extract(j.payload_json,'$.purpose')='collection_tag_publication'
              AND json_extract(j.payload_json,'$.build_id')=b.build_id
              AND json_extract(j.checkpoint_json,'$.projection_id')=p.projection_id
              AND EXISTS (SELECT 1 FROM app_state WHERE name='tag_source_read_seal:'||p.projection_id)
            """, (current, revision, source),
        ).first()
        if not row:
            return False
        header = checked(row[0], row[1])
        if (header.get("source_set_id") != source or header.get("previous_source_set_id") != source
                or header.get("activation_revision") != context["activation_revision"]
                or header.get("source_registry_revision") != context["source_registry_revision"]
                or header.get("taxonomy_revision") != revision - 1
                or header.get("activate") or header.get("deactivate") or header.get("manual_review")):
            return False
        current = header["expected_projection_id"]
        revision -= 1
    return current == previous


def check_context(owner, tx, guard, *, compute=True):
    owner.ingest.guard_auto_off(tx)
    require(
        same_catalog(
            owner.store, tx, guard["library_id"], guard["catalog_revision"], guard.get("catalog_scope")
        ),
        "SELECTION_STALE",
    )
    library = owner.assets.library(tx, guard["library_id"])
    require(
        library["enabled"] and not library["retired_at"] and library["revision"] == guard["library_revision"],
        "SELECTION_STALE",
    )
    require(owner.matches(tx, guard["context"], compute), "SOURCE_CONTEXT_STALE")
    projection_id = tx.connection.execute(
        text("SELECT projection_id FROM tag_source_active WHERE singleton=1")
    ).scalar_one()
    revision = owner.store.revision(tx, "taxonomy")
    require(
        (projection_id == guard["projection_id"] and revision == guard["taxonomy_revision"])
        or (compute and guard.get("catalog_scope") and automatic_projection_chain(
            tx, guard["context"], guard["projection_id"], guard["taxonomy_revision"], projection_id, revision
        )),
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
    recovering = set()
    for row in plan["pairs"]:
        require(row["source_id"] == source_id, "SOURCE_CONTEXT_STALE")
        if row["state"] == "MISSING" and row["reason"] in {
            "NO_RESULT",
            "NO_EXACT_RECIPE",
            "CANCELLED_RUN_PENDING",
        }:
            sha = row.get("sha256")
            require(isinstance(sha, str) and len(sha) == 64, "SELECTION_STALE")
            candidates[row["asset_id"]] = {"asset_id": row["asset_id"], "sha256": sha}
            if row["reason"] == "CANCELLED_RUN_PENDING":
                recovering.add(row["asset_id"])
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
    if "catalog_scope" in plan:
        guard["catalog_scope"] = plan["catalog_scope"]
    with c.store.read() as tx:
        check_context(owner, tx, guard)
        if not candidates:
            return receipt
        manifest = owner.vision.manifest(tx, member["fingerprint"])
        guard["target"] = {"fingerprint": member["fingerprint"], "recipe_id": snap["recipes"].get(source_id)}
        blocked = owner.protection.blocked(tx, list(candidates.values()))
        paths = {}
        for aid, asset in candidates.items():
            reason = (
                "PROTECTED_EVALUATION_ASSET"
                if aid in blocked
                else asset_reason(tx, guard, asset, pending=aid in recovering)
            )
            if reason:
                skip(aid, reason)
            elif len(paths) >= GPU_JOB_MAX_IMAGES:
                skip(aid, "BATCH_LIMIT")
                receipt["next_after"] = next(reversed(paths))
                receipt.setdefault("remaining_asset_ids", []).append(aid)
            else:
                paths[aid] = [
                    f
                    for f in owner.assets.detail(tx, aid)["files"]
                    if f["library_id"] == library_id and f["enabled"] and f["status"] == "AVAILABLE"
                ]
    if not paths:
        return receipt
    started = perf_counter()
    try:
        owner.vision.verify(manifest)
        decision = c.tagging.check_admission(manifest, stopping=stopping)
        target = recipe_target(decision, member["fingerprint"])
    except PVIError as exc:
        raise PVIError(exc.code, exc.message, exc.status, **(exc.details | {
            "stage": "MODEL_PREFLIGHT", "elapsed_ms": round((perf_counter() - started) * 1000, 2),
        })) from exc
    receipt["preflight"] = {"elapsed_ms": round((perf_counter() - started) * 1000, 2),
                            "attempts": decision.get("probe_attempts", 1), "device": target["device"]}
    requested = snap["recipes"].get(source_id)
    require(not requested or requested == target["recipe_id"], "MODEL_EXECUTION_RECIPE_REQUIRED")
    guard["target"] = target
    # Only an explicit GPU execution recipe may exceed the CPU-sized job. A
    # manual GPU failure requires replanning; it cannot switch this run to CPU.
    selected = decision.get("recipes", {}).get(target["device"], {})
    if selected.get("device") != "cuda:0" and len(paths) > CPU_FALLBACK_MAX_IMAGES:
        aids = list(paths)
        receipt["next_after"] = aids[CPU_FALLBACK_MAX_IMAGES - 1]
        for aid in aids[CPU_FALLBACK_MAX_IMAGES:]:
            skip(aid, "BATCH_LIMIT")
            receipt.setdefault("remaining_asset_ids", []).append(aid)
            del paths[aid]
    verified = {}
    originals = {}
    files = owner.assets.files
    for aid, copies in paths.items():
        if stopping is not None and stopping.is_set():
            raise PVIError("TASK_CANCELLED", "补扫已停止。", 409)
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
    with c.store.write() as tx:
        check_context(owner, tx, guard)
        blocked = owner.protection.blocked(tx, list(candidates.values()))
        active = active_prediction_assets(tx, member["profile_id"], candidates)
        historical = cancelled_owners(
            tx,
            library_id,
            member,
            context,
            [asset for aid, asset in candidates.items() if aid in recovering and aid not in active],
        )
        assets = []
        for aid, asset in candidates.items():
            reason = (
                "PROTECTED_EVALUATION_ASSET"
                if aid in blocked
                else "ACTIVE_RUN"
                if aid in active
                else "RESULT_CHANGED"
                if aid in recovering and aid not in historical
                else asset_reason(tx, guard, asset, pending=aid in recovering)
            )
            if reason:
                skip(aid, reason)
            else:
                assets.append(asset)
        if assets:
            current_catalog = c.store.revision(tx)
            if historical:
                guard["recovered_runs"] = {
                    a["asset_id"]: historical[a["asset_id"]] for a in assets if a["asset_id"] in historical
                }
            guard["exact_missing"] = [a["asset_id"] for a in assets if a["asset_id"] in exact_missing]
            frozen = dict(
                purpose="PREDICT",
                profile_id=member["profile_id"],
                assets=assets,
                catalog_revision=current_catalog,
                library_ids=[library_id],
                include_hidden=False,
                manual_missing=guard,
            )
            result = c.tagging.queue_frozen_selection(
                tx,
                "workflows.tags.predict",
                dict(profile_id=member["profile_id"], expected_catalog_revision=current_catalog),
                frozen,
                # Worker admission is already fenced by the frozen source and
                # file stamps. Keep the direct caller's final recipe recheck.
                admission=(member["fingerprint"], decision) if stopping is not None else None,
            )
            for asset in assets:
                aid = asset["asset_id"]
                if aid in historical:
                    tx.connection.exec_driver_sql(
                        "INSERT INTO app_state(name,value) VALUES(?,?)",
                        (f"{RECOVERY_KEY}{historical[aid]}:{aid}", result["run_id"]),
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
