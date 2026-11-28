"""Move named-group originals through verified, no-overwrite Windows renames."""

import hashlib
import hmac
import os
from contextlib import ExitStack
from pathlib import Path
from time import time

from fastapi import Request
from pydantic import Field, field_validator
from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.people.catalog import VISIBLE, current
from pvi_core.platform.config import StrictModel
from pvi_core.platform.file_safety import directory_guard, has_link
from services.api.gallery_files import checked_rename, identity


class Directory(StrictModel):
    library_id: str
    directory: str = Field(default="", max_length=2048)
    _path = field_validator("directory")(relative_path)


class Selection(Directory):
    group: str
    version: str
    assets: list[str] | None = Field(default=None, min_length=1, max_length=2000)
    create: bool = False


class Confirmation(Selection):
    preview: str = Field(pattern=r"^[0-9]{1,12}\.[0-9a-f]{64}$")


def root_path(c, tx, library_id):
    library = c.assets.library(tx, library_id)
    require(library["enabled"], "LIBRARY_DISABLED", "请选择一个启用的本地合集。")
    return c.assets.validate_root(library["root"])


def move_plan(c, tx, body, *, recover=False):
    rev, state, _ = current(tx)
    index_rev = tx.connection.execute(text("SELECT revision FROM people_index")).scalar_one()
    require(
        body.version == f"{index_rev}:{rev}:{c.store.revision(tx)}",
        "PEOPLE_GROUP_CHANGED",
        "人物组或文件登记已变化，请关闭后重新选择。",
    )
    group = state["groups"].get(body.group)
    require(group and group["name"].strip(), "GROUP_INVALID", "请选择已命名的聚类组。")
    members = set(group["items"])
    visible = {
        row.asset_id
        for row in tx.connection.execute(
            text(f"SELECT id,asset_id FROM people_faces WHERE asset_id IN ({VISIBLE})")
        )
        if row.id in members
    }
    ids = sorted(set(body.assets)) if body.assets is not None else sorted(visible)
    require(
        ids and len(ids) <= 2000 and set(ids) <= visible,
        "GROUP_SELECTION_CHANGED",
        "请选择此组中可用的原图，每次最多 2000 张。",
    )
    root = root_path(c, tx, body.library_id)
    folder = root / body.directory
    require(not has_link(folder), "ROOT_POLICY_VIOLATION", "目录不可使用链接。")
    if folder.is_dir():
        existing = folder
    else:
        require(
            body.create and not folder.exists() and folder.parent.is_dir(),
            "MOVE_FOLDER_NOT_FOUND",
            "请选择已有目录，或在已有目录下新建一层文件夹。",
        )
        existing = folder.parent
    device = existing.stat().st_dev
    planned = []
    destinations = set()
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
                not occupied and not (source.exists() and destination.exists()),
                "MOVE_NAME_CONFLICT",
                f"目标已有同名文件或登记：{source.name}",
            )
        candidate = destination if recover and not source.exists() else source
        require(candidate.is_file(), "FILE_CHANGED", f"原图不可用：{source.name}")
        if not recover and source != destination:
            require(not destination.exists(), "MOVE_NAME_CONFLICT", f"目标已有同名文件：{source.name}")
        info = candidate.stat()
        require(info.st_dev == device, "MOVE_VOLUME_CONFLICT", "原图和目标须位于同一磁盘卷。")
        planned.append(
            dict(
                file_id=row["file_id"],
                revision=row["revision"],
                asset_id=aid,
                sha256=asset["sha256"],
                source=str(source),
                target=str(destination),
                identity=identity(candidate),
                size=info.st_size,
                mtime=info.st_mtime_ns,
            )
        )
    return folder, planned


def register_people_moves(app, c, mutate, token):
    def sign(body, expires, rows, folder):
        value = checksum([body.model_dump(include=set(Selection.model_fields)), expires, rows, str(folder)])
        return hmac.new(token.encode(), value.encode(), hashlib.sha256).hexdigest()

    @app.post("/api/people/move/directories")
    def directories(body: Directory):
        with c.store.read() as tx:
            root = root_path(c, tx, body.library_id)
        folder = root / body.directory
        require(folder.is_dir() and not has_link(folder), "MOVE_FOLDER_NOT_FOUND", "目录不可用。")
        with directory_guard(folder):
            children = sorted(
                (p.name for p in folder.iterdir() if p.is_dir() and not has_link(p)),
                key=str.casefold,
            )
        return {"directories": children[:500]}

    @app.post("/api/people/move/preview")
    def preview(body: Selection):
        require(os.name == "nt", "WINDOWS_REQUIRED")
        with c.store.read() as tx:
            folder, rows = move_plan(c, tx, body)
        expires = int(time()) + 600
        moves = [r for r in rows if r["source"] != r["target"]]
        return {
            "preview": f"{expires}.{sign(body, expires, rows, folder)}",
            "directory": str(folder),
            "files": len(rows),
            "moves": len(moves),
            "sample": [r["source"] for r in moves[:10]],
        }

    @app.post("/api/people/move/confirm")
    def confirm(body: Confirmation, request: Request):
        require(os.name == "nt", "WINDOWS_REQUIRED")
        moved = []
        created = None
        with ExitStack() as guards:

            def write(tx):
                nonlocal created
                expiry, signature = body.preview.split(".")
                require(int(expiry) >= time(), "MOVE_PREVIEW_STALE", "移动预览已过期。")
                folder, rows = move_plan(c, tx, body, recover=True)
                require(
                    hmac.compare_digest(sign(body, int(expiry), rows, folder), signature),
                    "MOVE_PREVIEW_STALE",
                    "文件或目标已变化，请重新预览。",
                )
                if not folder.is_dir():
                    guards.enter_context(directory_guard(folder.parent))
                    folder.mkdir()
                    created = folder
                guards.enter_context(directory_guard(folder))
                keep = {folder}
                for row in rows:
                    old, new = Path(row["source"]), Path(row["target"])
                    if old.parent not in keep:
                        guards.enter_context(directory_guard(old.parent))
                        keep.add(old.parent)
                    if old == new:
                        continue
                    if old.exists():
                        checked_rename(old, new, row["identity"], row["sha256"])
                    else:
                        checked_rename(new, new, row["identity"], row["sha256"])
                    moved.append((old, new, row))
                    tx.connection.execute(
                        text(
                            "UPDATE asset_files SET library_id=:l,normalized_path=:p,last_seen_scan=NULL,"
                            "revision=revision+1 WHERE file_id=:f"
                        ),
                        {"l": body.library_id, "p": path_key(new), "f": row["file_id"]},
                    )
                if moved:
                    c.store.bump(tx, "catalog")
                    c.store.audit(
                        tx,
                        "people.move_files",
                        body.group,
                        {
                            "library_id": body.library_id,
                            "directory": body.directory,
                            "file_ids": [row["file_id"] for _, _, row in moved],
                        },
                    )
                return 200, {"moved": len(moved), "directory": str(folder)}

            try:
                return mutate(request, write)
            except Exception as exc:
                rollback_failed = False
                for old, new, row in reversed(moved):
                    try:
                        checked_rename(new, old, row["identity"], row["sha256"])
                    except (OSError, PVIError):
                        rollback_failed = True
                if rollback_failed:
                    raise PVIError(
                        "MOVE_RECOVERY_REQUIRED", "移动中断，请保留原确认并重试以核对文件位置。", 409
                    ) from exc
                if created is not None:
                    guards.close()
                    try:
                        created.rmdir()
                    except OSError:
                        pass
                if isinstance(exc, OSError):
                    raise PVIError(
                        "MOVE_IO_FAILED", "无法创建目录或读取文件，请检查磁盘与权限。", 409
                    ) from exc
                raise
