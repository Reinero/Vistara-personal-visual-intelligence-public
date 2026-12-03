"""Reconcile a moved collection into an already registered parent."""

import json
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, now
from pvi_core.platform.file_safety import directory_guard, has_link, path_key
from pvi_core.workflows.collection_lifecycle import refs

MERGED_DUPLICATE = "MERGED_DESTINATION_EXISTS"
TRANSFERABLE = {"MOVE", "REUSE"}


class CollectionMerge:
    def __init__(self, container):
        self.c = container

    def candidates(self, tx, library_id):
        source = self.c.assets.library(tx, library_id)
        require(not source["retired_at"], "LIBRARY_RETIRED")
        old_root = Path(source["root"])
        if old_root.exists() or has_link(old_root):
            return []
        result = []
        for library in self.c.assets.libraries(tx):
            if not library["enabled"] or library["library_id"] == library_id:
                continue
            candidate = Path(library["root"]) / old_root.name
            try:
                checked = self.c.assets.validate_root(str(candidate))
            except (OSError, PVIError):
                continue
            result.append({"target_library_id": library["library_id"], "root": str(checked)})
        return result

    def inputs(self, tx, request):
        source = self.c.assets.path_recovery_snapshot(tx, request.library_id)
        source.pop("catalog")
        target = self.c.assets.library(tx, request.target_library_id)
        require(target["enabled"] and not target["retired_at"], "LIBRARY_DISABLED", "请先启用目标合集。")
        old_root = Path(source["library"]["root"])
        require(not has_link(old_root), "ROOT_POLICY_VIOLATION")
        try:
            old_root.lstat()
        except FileNotFoundError:
            with directory_guard(old_root.parent):
                require(old_root.parent.is_dir(), "COLLECTION_SOURCE_UNREADABLE", "无法访问旧目录的上级。")
        except OSError as error:
            raise PVIError("COLLECTION_SOURCE_UNREADABLE", "无法确认旧目录已移走。", 409) from error
        else:
            raise PVIError("COLLECTION_SOURCE_REACHABLE", "旧目录仍然存在。确认剪切完成后再并入。", 409)
        root = self.c.assets.validate_root(request.root)
        parent = Path(target["root"])
        require(root != parent and root.is_relative_to(parent), "COLLECTION_MERGE_SCOPE",
                "请选择目标合集里的实际子目录。", status=422)
        source["files"] = sorted(
            (row for row in source["files"] if row["error_code"] != MERGED_DUPLICATE),
            key=lambda row: (row["normalized_path"], row["file_id"]),
        )
        require(source["files"], "COLLECTION_MERGE_EMPTY", "没有待并入的旧文件登记。", status=422)
        return source, target, root

    def snapshot(self, request):
        with self.c.store.read() as tx:
            return self.inputs(tx, request)

    def plan(self, tx, request, source, target, root, mapping):
        current = self.inputs(tx, request)
        require(checksum(current[:2]) == checksum((source, target)) and current[2] == root,
                "COLLECTION_PREVIEW_STALE", "合集登记已变化，请重新预览。")
        target_id = target["library_id"]
        paths = [path_key(root / row["relative_path"]) for row in mapping["items"]]
        rows = tx.connection.execute(text("""
            SELECT f.file_id,f.normalized_path,f.asset_id,f.status,f.error_code,f.revision
            FROM asset_files f JOIN json_each(:paths) p ON f.normalized_path=p.value
            WHERE f.library_id=:target ORDER BY f.file_id
        """), {"paths": json.dumps(paths), "target": target_id}).mappings()
        existing = {row["normalized_path"]: dict(row) for row in rows}
        retired = set(tx.connection.execute(text("""
            SELECT a.asset_id FROM assets a JOIN asset_files f USING(asset_id)
            WHERE f.library_id=:source AND a.retired_at IS NOT NULL
        """), {"source": request.library_id}).scalars())
        items = []
        for path, checked in zip(paths, mapping["items"], strict=True):
            item = dict(checked, path=path)
            row = existing.get(path)
            if item["state"] == "MATCHED":
                if item["asset_id"] in retired or (
                    row and (row["asset_id"] != item["asset_id"]
                             or row["error_code"] == "COLLECTION_MISSING_CLEANED")
                ):
                    item.update(state="CONFLICT", reason_code="DESTINATION_REGISTRATION_CONFLICT")
                elif row:
                    item.update(state="REUSE", destination_file_id=row["file_id"])
                else:
                    item["state"] = "MOVE"
            elif item["state"] == "CHANGED":
                item["state"] = "CONFLICT"
            items.append(item)
        counts = {key: sum(item["state"] == key for item in items)
                  for key in ("MOVE", "REUSE", "MISSING", "CONFLICT", "UNVERIFIED", "UNREADABLE")}
        related = {request.library_id, target_id}
        related.update(paths)
        related.update(item["file_id"] for item in items)
        related.update(item["asset_id"] for item in items if item["asset_id"])
        related.update(row["file_id"] for row in existing.values())
        running = tx.connection.execute(text("""
            SELECT job_id,kind,library_id,payload_json FROM jobs WHERE state IN ('QUEUED','RUNNING','PAUSED')
        """)).all()
        busy = False
        for job_id, kind, library_id, encoded in running:
            payload = json.loads(encoded)
            if library_id in related or refs(payload, related) or (kind == "people.scan" and not library_id):
                busy = True
                break
            if kind in {"workflows.tags.predict", "workflows.tags.legacy_import"}:
                table = "tag_prediction_runs" if kind == "workflows.tags.predict" else "tag_import_runs"
                frozen = tx.connection.execute(
                    text(f"SELECT manifest_json FROM {table} WHERE job_id=:id"), {"id": job_id}
                ).scalars()
                if any(refs(json.loads(manifest), related) for manifest in frozen):
                    busy = True
                    break
        if not busy:
            busy = bool(tx.connection.execute(text("""
                SELECT 1 FROM ingest_preparations p
                JOIN ingest_batches b USING(preparation_id)
                LEFT JOIN ingest_tag_intents i USING(batch_id)
                WHERE p.library_id IN (:source,:target)
                AND (b.state IN ('QUEUED','RUNNING','PAUSED') OR
                     b.error_code='AUTO_PROCESS_CONFLICT' OR
                     i.state IN ('WAITING_INGEST','WAITING','QUEUED','RUNNING','PUBLISHING'))
                LIMIT 1
            """), {"source": request.library_id, "target": target_id}).scalar())
        blockers = []
        if busy:
            blockers.append("相关合集或文件仍有排队、运行或暂停的任务，请处理后重新预览。")
        ready = counts["MOVE"] + counts["REUSE"]
        if not ready:
            blockers.append("没有通过内容核对的文件可并入。")
        summary = {
            "kind": "merge", "root": str(root), "source": source["library"]["display_name"],
            "target": target["display_name"], "counts": counts, "items": items, "blockers": blockers,
            "verification": {"hashed_bytes": mapping["hashed_bytes"], "reused_files": mapping["reused_files"]},
            "libraries": [source["library"], target],
            "source_will_retire": bool(ready and ready == len(items)),
            "home_scope": {"library": target_id, "directory": root.relative_to(Path(target["root"])).as_posix()},
        }
        return summary, checksum([source, target, mapping["mapping_checksum"], list(existing.values()), items])

    def commit(self, tx, request, source, target, root, mapping, expected, operation):
        from pvi_core.kernel.people_move_reservation import require_unreserved_libraries

        require_unreserved_libraries(tx, (request.library_id, request.target_library_id))
        view, fingerprint = self.plan(tx, request, source, target, root, mapping)
        require(fingerprint == expected, "COLLECTION_PREVIEW_STALE", "文件或登记已变化，请重新预览。")
        if view["blockers"]:
            raise PVIError("COLLECTION_BLOCKED", " ".join(view["blockers"]), 409)
        db = tx.connection
        for item in view["items"]:
            if item["state"] not in TRANSFERABLE:
                continue
            updating = item["file_id"] if item["state"] == "MOVE" else item["destination_file_id"]
            db.execute(text("""
                UPDATE asset_files SET library_id=:library,normalized_path=:path,size=:size,
                    mtime_ns=:mtime,status='AVAILABLE',status_before_disable=NULL,error_code=NULL,
                    last_seen_scan=NULL,revision=revision+1 WHERE file_id=:id
            """), {"library": request.target_library_id, "path": item["path"], "size": item["size"],
                   "mtime": item["mtime_ns"], "id": updating})
            if item["state"] == "REUSE":
                db.execute(text("""
                    UPDATE asset_files SET status_before_disable=COALESCE(status_before_disable,status),
                        status='DISABLED',error_code=:reason,revision=revision+1 WHERE file_id=:id
                """), {"reason": MERGED_DUPLICATE, "id": item["file_id"]})
        source_id = request.library_id
        if view["source_will_retire"]:
            db.execute(text("""
                UPDATE libraries SET retired_at=:stamp,enabled=0,root_key=:key,revision=revision+1
                WHERE library_id=:id
            """), {"stamp": now(), "key": f"retired:{source_id}", "id": source_id})
        else:
            db.execute(text("UPDATE libraries SET revision=revision+1 WHERE library_id=:id"), {"id": source_id})
        db.execute(text("UPDATE libraries SET revision=revision+1 WHERE library_id=:id"),
                   {"id": request.target_library_id})
        self.c.store.bump(tx)
        receipt = dict(view, operation_id=operation, library_id=request.target_library_id,
                       job_id=None, projection_job=None, source_retired=view["source_will_retire"])
        db.execute(text("""
            INSERT INTO collection_lifecycle(operation_id,action,library_id,result_json,created_at)
            VALUES(:id,'merge',:library,:result,:stamp)
        """), {"id": operation, "library": request.target_library_id,
               "result": json.dumps(receipt, ensure_ascii=False), "stamp": now()})
        self.c.store.audit(tx, "collections.merge", operation,
                           {"source": source_id, "target": request.target_library_id, "counts": view["counts"]})
        return receipt
