"""Move named-group originals through verified, no-overwrite Windows renames."""

import hashlib
import hmac
import json
import os
from bisect import bisect_right
from pathlib import Path
from time import time

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import Field, field_validator
from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.people_move_reservation import pending_move
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.people.catalog import VISIBLE, current
from pvi_core.platform.config import StrictModel
from pvi_core.platform.file_safety import directory_guard, has_link
from services.api.local_file_moves import (
    execute,
    operation_lock,
    recover,
    recover_pending,
    reserve,
    validate_catalogue,
)


class Directory(StrictModel):
    library_id: str
    directory: str = Field(default="", max_length=2048)
    _path = field_validator("directory")(relative_path)


class DirectoryPage(Directory):
    after: str | None = Field(default=None, max_length=255)


class Selection(Directory):
    group: str
    version: str
    assets: list[str] | None = Field(default=None, min_length=1, max_length=2000)
    create: bool = False


class Confirmation(Selection):
    preview: str = Field(pattern=r"^[0-9]{1,12}\.[0-9a-f]{64}$")


def root_path(c, library):
    require(library["enabled"], "LIBRARY_DISABLED", "请选择一个启用的本地合集。")
    return c.assets.validate_root(library["root"])


def visible_group_assets(tx, group, selected):
    filters = " AND p.asset_id IN (SELECT value FROM json_each(:selected))" if selected is not None else ""
    return set(tx.connection.execute(text(f"""
        SELECT DISTINCT p.asset_id
        FROM json_each(:members) AS member
        CROSS JOIN people_faces p ON p.id=member.value
        WHERE EXISTS ({VISIBLE} AND f.asset_id=p.asset_id){filters}
        LIMIT 2001
        """), {"members": json.dumps(group["items"]), "selected": json.dumps(selected or [])}
    ).scalars())


def move_plan(c, tx, body):
    _, state, _ = current(tx)
    group = state["groups"].get(body.group)
    require(group and group["name"].strip(), "GROUP_INVALID", "请选择已命名的聚类组。")
    selected = sorted(set(body.assets)) if body.assets is not None else None
    visible = visible_group_assets(tx, group, selected)
    ids = sorted(visible) if selected is None else selected
    require(
        ids and len(ids) <= 2000 and set(ids) <= visible,
        "GROUP_SELECTION_CHANGED",
        "请选择此组中可用的原图，每次最多 2000 张。",
    )
    library = c.assets.library(tx, body.library_id)
    root = root_path(c, library)
    folder = root / body.directory
    require(not has_link(folder), "ROOT_POLICY_VIOLATION", "目录不可使用链接。")
    folder_exists = folder.is_dir()
    if folder_exists:
        existing = folder
    else:
        require(
            body.create and not folder.exists() and folder.parent.is_dir(),
            "MOVE_FOLDER_NOT_FOUND",
            "请选择已有目录，或在已有目录下新建一层文件夹。",
        )
        existing = folder.parent
    info = existing.stat(follow_symlinks=False)
    destination_state = {"exists": folder_exists, "identity": f"{info.st_dev}:{info.st_ino}"}
    device = info.st_dev
    planned = []
    destinations = set()
    roots = {body.library_id: library["root"]}
    for aid in ids:
        asset = c.assets.detail(tx, aid)
        files = [f for f in asset["files"] if f["enabled"] and f["status"] == "AVAILABLE"]
        preferred = [f for f in files if f["library_id"] == body.library_id]
        already = [f for f in preferred if Path(f["normalized_path"]).parent == folder]
        choices = already or preferred or files
        require(len(choices) == 1, "MOVE_COPY_AMBIGUOUS", "选中原图有多个可用副本，请选择含唯一副本的合集。")
        row = choices[0]
        source = Path(row["normalized_path"])
        destination = folder / source.name
        if destination == source:
            destination = source
        source_lib = row["library_id"]
        roots[source_lib] = row["root"]
        require(
            source.is_relative_to(Path(row["root"])) and not has_link(source) and not has_link(destination),
            "ROOT_POLICY_VIOLATION",
        )
        require(
            not c.jobs.busy(tx, source_lib) and not c.jobs.busy(tx, body.library_id),
            "LIBRARY_BUSY",
            "请等待相关合集的入库任务完成后再移动。",
        )
        target = path_key(destination)
        require(target not in destinations, "MOVE_NAME_CONFLICT", f"选中的原图同名：{source.name}")
        destinations.add(target)
        if source != destination:
            occupied = tx.connection.execute(
                text("SELECT 1 FROM asset_files WHERE library_id=:l AND normalized_path=:p"),
                {"l": body.library_id, "p": target},
            ).scalar()
            require(
                not occupied and not destination.exists(),
                "MOVE_NAME_CONFLICT",
                f"目标已有同名文件或登记：{source.name}",
            )
        require(source.is_file(), "FILE_CHANGED", f"原图不可用：{source.name}")
        info = source.stat(follow_symlinks=False)
        require(info.st_dev == device, "MOVE_VOLUME_CONFLICT", "原图和目标须位于同一磁盘卷。")
        planned.append(
            dict(
                file_id=row["file_id"],
                revision=row["revision"],
                asset_id=aid,
                sha256=asset["sha256"],
                source=str(source),
                library_id=source_lib,
                target=str(destination),
                target_key=target,
                identity=f"{info.st_dev}:{info.st_ino}",
                size=info.st_size,
                mtime=info.st_mtime_ns,
            )
        )
    return {
        "folder": str(folder), "create": body.create, "roots": roots, "destination_state": destination_state,
        "library_id": body.library_id, "directory": body.directory,
        "group": body.group, "group_state": group, "selected": selected, "rows": planned,
    }


def validate_group(tx, intent):
    _, state, _ = current(tx)
    group = state["groups"].get(intent["group"])
    require(group == intent["group_state"] and visible_group_assets(tx, group, intent["selected"]) == {
        row["asset_id"] for row in intent["rows"]
    }, "PEOPLE_GROUP_CHANGED",
            "人物组在移动期间已变化，请重新预览。")


def commit_catalogue(c, tx, intent):
    validate_catalogue(c, tx, intent)
    validate_group(tx, intent)
    rows = [row for row in intent["rows"] if row["source"] != row["target"]]
    if rows:
        tx.connection.execute(text("""UPDATE asset_files SET library_id=:library,normalized_path=:target_key,
            last_seen_scan=NULL,revision=revision+1 WHERE file_id=:file_id"""),
            [row | {"library": intent["library_id"]} for row in rows])
        c.store.bump(tx, "catalog")
        c.store.audit(tx, "people.move_files", intent["group"], {
            "library_id": intent["library_id"], "directory": intent["directory"],
            "file_ids": [row["file_id"] for row in rows],
        })
    return 200, {"moved": len(rows), "directory": intent["folder"]}


def register_people_moves(app, c, token):
    def sign(body, expires, intent):
        value = checksum([body.model_dump(exclude={"version", "preview"}), expires, intent])
        return hmac.new(token.encode(), value.encode(), hashlib.sha256).hexdigest()

    @app.post("/api/people/move/directories")
    def directories(body: DirectoryPage):
        with c.store.read() as tx:
            root = root_path(c, c.assets.library(tx, body.library_id))
        folder = root / body.directory
        require(folder.is_dir() and not has_link(folder), "MOVE_FOLDER_NOT_FOUND", "目录不可用。")

        def order(name):
            return name.casefold(), name

        with directory_guard(folder):
            children = sorted(
                (p.name for p in folder.iterdir() if p.is_dir() and not has_link(p)),
                key=order,
            )
        start = bisect_right(children, order(body.after), key=order) if body.after is not None else 0
        end = start + 500
        return {"directories": children[start:end], "total": len(children),
                "next_cursor": children[end - 1] if end < len(children) else None}

    @app.post("/api/people/move/preview")
    def preview(body: Selection):
        require(os.name == "nt", "WINDOWS_REQUIRED")
        with c.store.read() as tx:
            waiting = pending_move(tx) is not None
        if waiting:
            recover(c)
        with c.store.read() as tx:
            intent = move_plan(c, tx, body)
        expires = int(time()) + 600
        rows = intent["rows"]
        moves = [r for r in rows if r["source"] != r["target"]]
        return {
            "preview": f"{expires}.{sign(body, expires, intent)}",
            "directory": intent["folder"],
            "files": len(rows),
            "moves": len(moves),
            "sample": [r["source"] for r in moves[:10]],
        }

    @app.post("/api/people/move/confirm")
    def confirm(body: Confirmation, request: Request):
        require(os.name == "nt", "WINDOWS_REQUIRED")
        key = request.headers.get("idempotency-key", "")
        require(bool(key) and len(key) <= 128, "IDEMPOTENCY_KEY_REQUIRED", "缺少有效的操作标识。", 422)
        args = (request.method, request.url.path, key, request.state.payload)
        with operation_lock(c):
            replayed = c.store.replay(*args)
            if replayed:
                status, result = replayed
                return JSONResponse(result, status_code=status)
            recover_pending(c)

            expiry, signature = body.preview.split(".")
            require(int(expiry) >= time(), "MOVE_PREVIEW_STALE", "移动预览已过期。")
            try:
                with c.store.read() as tx:
                    intent = move_plan(c, tx, body)
            except PVIError as exc:
                if exc.code in {
                    "GROUP_INVALID", "GROUP_SELECTION_CHANGED", "MOVE_COPY_AMBIGUOUS", "FILE_CHANGED",
                    "MOVE_NAME_CONFLICT", "MOVE_FOLDER_NOT_FOUND", "MOVE_VOLUME_CONFLICT", "LIBRARY_DISABLED",
                    "LIBRARY_NOT_FOUND", "INVALID_LIBRARY_ROOT", "ROOT_POLICY_VIOLATION", "NOT_FOUND",
                }:
                    raise PVIError("MOVE_PREVIEW_STALE", "人物组、文件或目标已变化，请重新预览。", 409,
                                   reason=exc.code) from exc
                raise
            except (FileNotFoundError, NotADirectoryError) as exc:
                raise PVIError("MOVE_PREVIEW_STALE", "文件或目标目录已变化，请重新预览。", 409) from exc
            require(hmac.compare_digest(sign(body, int(expiry), intent), signature),
                    "MOVE_PREVIEW_STALE", "人物组、文件或目标已变化，请重新预览。")
            with c.store.write() as tx:
                validate_group(tx, intent)
                reserve(c, tx, intent)

            try:
                status, result = execute(c, args, intent, lambda tx: commit_catalogue(c, tx, intent))
            except PVIError as exc:
                if exc.code == "FILE_CHANGED":
                    raise PVIError("MOVE_PREVIEW_STALE", "原图已变化，请重新预览。", 409) from exc
                raise
            return JSONResponse(result, status_code=status)
