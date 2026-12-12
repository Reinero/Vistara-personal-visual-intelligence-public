"""Atomic local collection retirement and ownership transfer."""

import json
from collections import Counter
from pathlib import Path

from sqlalchemy import bindparam, text

from pvi_core.kernel.people_move_reservation import require_unreserved_libraries
from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError, now
from pvi_core.people.catalog import current
from pvi_core.people.retirement import cluster_python, remove_observations
from pvi_core.workflows.collection_automation import OPTIONS, set_options

# These owners lack a collection-level operation that can detach current
# references while preserving all immutable provenance.
PROTECTED = {
    "manual_album_members": ("asset_id", "手工相册成员"),
    "annotation_project_assets": ("asset_id", "受保护的标注项目"),
    "annotation_items": ("asset_id", "受保护的标注条目"),
    "annotation_cluster_members": ("asset_id", "受保护的标注分组"),
    "embeddings": ("asset_id", "受保护的视觉索引"),
    "tag_legacy_batches": ("asset_id", "历史外部标签导入"),
}
IMPACT = {
    "tag_prediction_artifacts": "历史预测工件",
    "tag_prediction_assignments": "当前预测",
    "people_scans": "人物扫描记录",
    "people_faces": "人物框",
    "asset_organization_events": "个人整理历史",
    "tag_correction_events": "标签修订历史",
}


def select_in(tx, sql, ids, **params):
    return tx.connection.execute(
        text(sql).bindparams(bindparam("ids", expanding=True)), {"ids": sorted(ids), **params}
    )


def refs(value, ids):
    if isinstance(value, str):
        return value in ids
    if isinstance(value, dict):
        return any(refs(v, ids) for v in value.values())
    if isinstance(value, list):
        return any(refs(v, ids) for v in value)
    return False


class CollectionLifecycle:
    def __init__(self, container):
        self.c = container

    def preview(self, tx, request, *, excluding_job=None):
        c = self.c
        db = tx.connection
        rows = c.assets.libraries(tx)
        blockers = []
        root = None
        roots = []
        if request.action in {"remove", "rescan"}:
            roots = [r for r in rows if r["library_id"] == request.library_id]
            if not roots:
                raise PVIError("LIBRARY_NOT_FOUND", "合集已经移除或接管，请刷新。", 404)
            kind = request.action
            root = Path(roots[0]["root"])
            if kind == "rescan":
                root = c.assets.validate_root(str(root))
                if not roots[0]["enabled"]:
                    blockers.append("请先启用合集。")
        else:
            root = c.assets.validate_root(request.root)
            same = next((r for r in rows if root == Path(r["root"])), None)
            ancestor = next(
                (r for r in rows if root != Path(r["root"]) and root.is_relative_to(Path(r["root"]))), None
            )
            if same:
                roots = [same]
                kind = "exists" if same["enabled"] else "restore"
            elif ancestor:
                roots = [ancestor]
                kind = "inside"
            else:
                roots = [r for r in rows if Path(r["root"]).is_relative_to(root)]
                kind = "takeover" if roots else "add"
        lids = {r["library_id"] for r in roots}
        files = select_in(
            tx,
            """SELECT file_id,library_id,asset_id,normalized_path,status,revision
                           FROM asset_files WHERE library_id IN :ids ORDER BY file_id""",
            lids,
        ).all()
        assets = {r.asset_id for r in files if r.asset_id}
        other_files = select_in(
            tx,
            """SELECT f.asset_id,f.file_id,f.revision,l.library_id,l.revision
            FROM asset_files f JOIN libraries l USING(library_id)
            WHERE l.retired_at IS NULL AND f.asset_id IN :ids
            AND l.library_id NOT IN (SELECT value FROM json_each(:roots)) ORDER BY f.file_id""",
            assets,
            roots=json.dumps(sorted(lids)),
        ).all()
        shared = {f.asset_id for f in other_files}
        exclusive = assets - shared
        if kind == "takeover":
            paths = [Path(r.normalized_path) for r in files]
            if len(set(paths)) != len(paths) or any(not path.is_relative_to(root) for path in paths):
                blockers.append("子合集存在冲突或超出父目录的登记路径，无法安全接管。")
        file_ids = {f.file_id for f in files}
        counts = {
            "roots": len(roots),
            "files": len(files),
            "assets": len(assets),
            "exclusive": len(exclusive),
            "shared": len(shared),
        }
        related = lids | assets | file_ids
        busy = []
        for job in db.execute(
            text("""SELECT job_id,kind,library_id,payload_json,state
                                      FROM jobs WHERE state IN ('QUEUED','RUNNING')""")
        ):
            if job.job_id == excluding_job:
                continue
            payload = json.loads(job.payload_json)
            matches = job.library_id in lids or refs(payload, related)
            if assets and job.kind in {"workflows.tags.predict", "workflows.tags.legacy_import"}:
                table = "tag_prediction_runs" if job.kind.endswith("predict") else "tag_import_runs"
                frozen = db.execute(
                    text(f"SELECT manifest_json FROM {table} WHERE job_id=:id"), {"id": job.job_id}
                ).scalars()
                matches = matches or any(refs(json.loads(item), related) for item in frozen)
            if (
                assets
                and kind == "remove"
                and job.kind
                in {
                    "workflows.rebuild_visual",
                    "workflows.tags.project",
                    "workflows.tags.source_set_build",
                }
            ):
                matches = True
            if related and not matches:
                sources = {
                    "assets.selection_prepare": ("asset_selections", "input_json"),
                    "assets.member_selection_prepare": ("asset_selections", "input_json"),
                    "assets.organization_batch": ("organization_attempts", "data_json"),
                    "collections.manual_members": ("manual_member_attempts", "targets_json"),
                }
                if job.kind in sources:
                    table, column = sources[job.kind]
                    frozen = db.execute(
                        text(f"SELECT {column} FROM {table} WHERE job_id=:id"), {"id": job.job_id}
                    ).scalars()
                    matches = any(refs(json.loads(item), related) for item in frozen)
            if matches:
                busy.append((job.job_id, job.state))
        deferred = busy and kind == "remove" and getattr(request, "background", False)
        if busy and not deferred and kind not in {"exists", "inside"}:
            blockers.append("涉及此合集或资产的任务正在排队、暂停或运行。请完成或取消任务后重新预览。")
        settings = c.tag_governance.settings(tx)
        if kind == "takeover" and settings["auto_process_new"]:
            scope = settings["library_scope"]
            if scope["mode"] != "FIXED_IDS" or lids.intersection(scope["ids"]):
                blockers.append("自动打标覆盖了受影响范围。请先关闭该范围的自动处理，再预览接管。")
        if kind == "remove":
            for table, (column, label) in PROTECTED.items():
                n = select_in(
                    tx, f"SELECT count(*) FROM {table} WHERE {column} IN :ids", exclusive
                ).scalar_one()
                if n:
                    blockers.append(f"{label}有 {n} 条仍在使用，当前无法安全解除这些引用。")
            for table, label in IMPACT.items():
                counts[label] = select_in(
                    tx, f"SELECT count(*) FROM {table} WHERE asset_id IN :ids", exclusive
                ).scalar_one()
            face_ids = set(
                select_in(tx, "SELECT id FROM people_faces WHERE asset_id IN :ids", exclusive).scalars()
            )
            _, people, _ = current(tx)
            counts["人工组成员"] = sum(i in face_ids for g in people["groups"].values() for i in g["items"])
            counts["跳过人物"] = sum(i in face_ids for i in people["skipped"])
            if counts["人物框"]:
                from pvi_core.people.distances import graph_metadata, layout

                n = db.execute(text("SELECT count(*) FROM people_faces")).scalar_one()
                if layout(tx)[2] != n and not graph_metadata(tx):
                    blockers.append("当前人物距离矩阵不完整，无法安全更新全库索引。")
                if n - counts["人物框"] > 2 and not graph_metadata(tx):
                    try:
                        cluster_python()
                    except PVIError:
                        blockers.append("本机人物运行环境不可用，无法安全重建全库人物索引。")
        if kind == "inside":
            blockers.append("此路径已属于下列合集。请在 Home 使用该合集下的子目录范围。")
        if kind == "exists":
            blockers.append("此目录已登记。")
        per_root = Counter(r.library_id for r in files)
        root_assets = {lid: set() for lid in lids}
        for row in files:
            if row.asset_id:
                root_assets[row.library_id].add(row.asset_id)
        view = dict(
            kind=kind,
            root=str(root),
            counts=counts,
            blockers=blockers,
            **({"wait_for_tasks": True} if deferred else {}),
            libraries=[
                dict(
                    r,
                    file_count=per_root[r["library_id"]],
                    shared_count=len(root_assets[r["library_id"]] & shared),
                )
                for r in roots
            ],
        )
        if kind in {"inside", "exists"} and roots[0]["enabled"]:
            relative = root.relative_to(Path(roots[0]["root"]))
            view["home_scope"] = {
                "library": roots[0]["library_id"],
                "directory": "" if relative == Path(".") else relative.as_posix(),
            }
        if kind == "remove" and getattr(request, "background", False):
            # Bind affected identities and personal state, independently of queue progress.
            scope = {
                "root": [r["root_key"] for r in roots],
                "files": [list(row) for row in files],
                "exclusive": sorted(exclusive),
                "counts": counts,
                "faces": sorted(face_ids),
                "groups": {key: [group.get("name"), sorted(face_ids.intersection(group["items"]))]
                           for key, group in people["groups"].items() if face_ids.intersection(group["items"])},
                "skipped": sorted(face_ids.intersection(people["skipped"])),
            }
            for table, order in (("asset_visibility", "asset_id"), ("people_scans", "asset_id"),
                                 ("tag_prediction_assignments", "asset_id,profile_id")):
                scope[table] = [list(row) for row in select_in(
                    tx, f"SELECT * FROM {table} WHERE asset_id IN :ids ORDER BY {order}", exclusive)]
            if deferred:
                view["waiting_job_ids"] = sorted(identity for identity, _ in busy)
            return view, checksum(scope), root, lids, exclusive
        root_jobs = select_in(
            tx,
            """SELECT job_id,state FROM jobs WHERE library_id IN :ids
                              ORDER BY job_id""",
            lids,
        ).all()
        stamp = checksum(
            {
                "view": view,
                "files": [list(r) for r in files],
                "other_files": [list(r) for r in other_files],
                "exclusive": sorted(exclusive),
                "busy": sorted(busy),
                "root_jobs": [list(r) for r in root_jobs],
                "settings": settings["revision"],
                "epoch": c.store.epoch(tx),
                "project": c.store.local_user(tx),
                "watermarks": [c.store.revision(tx, k) for k in ("taxonomy", "prediction")],
                "people": list(
                    db.execute(
                        text(
                            "SELECT revision,(SELECT coalesce(max(rev),0) FROM people_edits) "
                            "FROM people_index"
                        )
                    ).one()
                ),
            }
        )
        return view, stamp, root, lids, exclusive

    def commit(self, tx, request, fingerprint, operation, *, removal_job=None, planned=None):
        c = self.c
        db = tx.connection
        view, stamp, root, lids, exclusive = planned or self.preview(tx, request, excluding_job=removal_job)
        if stamp != fingerprint:
            raise PVIError("COLLECTION_PREVIEW_STALE", "合集影响已变化，请重新预览。", 409)
        if view["blockers"]:
            raise PVIError("COLLECTION_BLOCKED", " ".join(view["blockers"]), 409)
        kind = view["kind"]
        stamp_time = now()
        if kind in {"remove", "takeover"}:
            require_unreserved_libraries(tx, lids)
            for lid in sorted(lids):
                db.execute(
                    text(
                        "UPDATE libraries SET retired_at=:t,enabled=0,root_key=:key,revision=revision+1 "
                        "WHERE library_id=:id"
                    ),
                    {"t": stamp_time, "id": lid, "key": f"retired:{lid}"},
                )
            c.store.bump(tx)
        job_id, projection_job = removal_job, None
        if kind == "remove":
            lid = request.library_id
            db.execute(text("DELETE FROM app_state WHERE name>=:lo AND name<:hi"), {
                "lo": f"scope-hash:{lid}:", "hi": f"scope-hash:{lid};",
            })
            select_in(
                tx,
                """UPDATE asset_files SET status_before_disable=status,status='DISABLED',
                      revision=revision+1 WHERE library_id IN :ids""",
                lids,
            )
            if exclusive:
                remove_observations(tx, exclusive)
                select_in(tx, "DELETE FROM tag_prediction_assignments WHERE asset_id IN :ids", exclusive)
                select_in(tx, "DELETE FROM asset_visibility WHERE asset_id IN :ids", exclusive)
                db.execute(
                    text(
                        "UPDATE assets SET retired_at=:t,thumbnail_ref=NULL,phash=NULL WHERE asset_id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"t": stamp_time, "ids": sorted(exclusive)},
                )
                c.store.bump(tx, "prediction")
                c.store.bump(tx, "taxonomy")
                if c.tag_governance.active(tx)["projection_id"]:
                    projection_job = c.tag_projection.rebuild(tx, purpose="collection_tag_cleanup")["job_id"]
        else:
            if kind in {"add", "restore"}:
                c.tag_governance.manual_scan_only(tx)
            if kind == "restore":
                old = view["libraries"][0]
                library = c.workflows.set_enabled(tx, old["library_id"], True, old["revision"])
            elif kind == "rescan":
                library = view["libraries"][0]
            else:
                library = c.assets.register(tx, str(root), request.display_name or root.name or str(root))
                library = set_options(c, tx, library, {key: getattr(request, key, False) for key in OPTIONS})
            lid = library["library_id"]
            if kind == "takeover":
                db.execute(
                    text("""UPDATE asset_files SET library_id=:library,revision=revision+1,
                    error_code=CASE WHEN status='DISABLED' AND error_code IS NOT 'COLLECTION_MISSING_CLEANED'
                                    THEN 'REVERIFY_REQUIRED' ELSE error_code END,
                    status=CASE WHEN status='DISABLED' AND status_before_disable='MISSING' THEN 'MISSING'
                                WHEN status='DISABLED' THEN 'UNREADABLE' ELSE status END
                    WHERE library_id IN :ids""").bindparams(bindparam("ids", expanding=True)),
                    {"library": lid, "ids": sorted(lids)},
                )
            if getattr(request, "digikam_catalog", False) and kind in {"add", "takeover", "restore"}:
                enabled, database = c.assets.files.digikam_settings.selection(tx)
                if not enabled:
                    raise PVIError("DIGIKAM_NOT_ENABLED", "请先在「合集」中启用 digiKam 缩略图。", 409)
                c.assets.files.digikam_settings.catalog_database(database)
                db.execute(text("INSERT OR IGNORE INTO digikam_collections(library_id) VALUES(:lib)"), {"lib": lid})
            job_id = c.workflows.queue(
                tx, lid, force_verify=kind in {"takeover", "rescan"}, catalog_only=True
            )["job_id"]
        receipt = dict(
            view, operation_id=operation, library_id=lid, job_id=job_id, projection_job=projection_job
        )
        db.execute(
            text("""INSERT INTO collection_lifecycle VALUES(:id,:kind,:library,:result,:time)
                 ON CONFLICT(operation_id) DO UPDATE SET result_json=excluded.result_json"""),
            {
                "id": operation,
                "kind": kind,
                "library": lid,
                "result": json.dumps(receipt),
                "time": stamp_time,
            },
        )
        return receipt


def run_removal(container, job, stopping):
    from types import SimpleNamespace

    job_id, token = job["job_id"], job["lease_token"]
    with container.store.write() as tx:
        state = container.jobs.guard(tx, job_id, token)
        if stopping.is_set() or state["cancel_requested"]:
            container.jobs.yield_claim(tx, job_id, token)
            return
        payload = job["payload"]
        request = SimpleNamespace(**payload["selection"])
        current = container.assets.library(tx, request.library_id)
        if current["root_key"] != payload["root_key"] or current["retired_at"]:
            container.jobs.finish(tx, job_id, token, "FAILED", {
                "code": "COLLECTION_PREVIEW_STALE", "message": "合集已变化，请重新预览并确认移除。"})
            return
        owner = CollectionLifecycle(container)
        planned = owner.preview(tx, request, excluding_job=job_id)
        if planned[1] != payload.get("confirmed_scope"):
            container.jobs.finish(tx, job_id, token, "FAILED", {
                "code": "COLLECTION_PREVIEW_STALE", "message": "移除范围已变化，请重新预览并确认移除。"})
            return
        if planned[0].get("wait_for_tasks") and not planned[0]["blockers"]:
            container.jobs.checkpoint(tx, job_id, token, {"waiting_job_ids": planned[0]["waiting_job_ids"]})
            container.jobs.yield_claim(tx, job_id, token)
        else:
            owner.commit(tx, request, planned[1], payload["operation"], removal_job=job_id, planned=planned)
            container.jobs.finish(tx, job_id, token, "SUCCEEDED")
