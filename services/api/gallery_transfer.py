"""File clipboard transfers scoped to registered collection destinations."""

import os
from pathlib import Path
from typing import Literal

from fastapi import Request
from pydantic import Field, field_validator
from sqlalchemy import text

from pvi_core.assets.adapters.file_mutations import identity
from pvi_core.assets.raster import EXTENSIONS
from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.platform.file_safety import directory_guard, has_link, path_key
from services.api.gallery_files import FileSelection, selected_file
from services.api.local_file_moves import (
    execute,
    operation_lock,
    recover_pending,
    reserve,
    staged_transfer,
    validate_catalogue,
)


class Destination(StrictModel):
    library_id: str
    directory: str = ""

    _directory = field_validator("directory")(relative_path)


class Selection(StrictModel):
    assets: list[str] = Field(min_length=1, max_length=100)
    library_id: str | None = None
    directory: str | None = None

    @field_validator("directory")
    @classmethod
    def valid_directory(cls, value):
        return None if value is None else relative_path(value)


class Source(FileSelection):
    asset_id: str


class Transfer(Destination):
    mode: Literal["copy", "cut"] = "copy"
    sources: list[Source] = Field(default_factory=list, max_length=100)
    external: list[str] = Field(default_factory=list, max_length=100)


def resolve_folder(c, tx, body):
    lib = c.assets.library(tx, body.library_id)
    require(lib["enabled"], "LIBRARY_DISABLED", "目标合集已停用。")
    root = c.assets.validate_root(lib["root"])
    folder = root / body.directory
    require(folder.is_dir() and not has_link(folder), "MOVE_FOLDER_NOT_FOUND", "目标目录不可用。")
    return lib, folder


def register_gallery_transfer(app, c):
    @app.post("/api/gallery/clipboard-selection")
    def clipboard_selection(body: Selection):
        chosen = []
        with c.store.read() as tx:
            for aid in dict.fromkeys(body.assets):
                asset = c.assets.detail(tx, aid)
                files = [f for f in asset["files"] if f["enabled"] and f["status"] == "AVAILABLE"]
                if body.library_id:
                    scoped = [f for f in files if f["library_id"] == body.library_id]
                    if scoped and body.directory is not None:
                        exact = [
                            f
                            for f in scoped
                            if Path(f["normalized_path"]).parent == Path(f["root"]) / body.directory
                        ]
                        scoped = exact
                    files = scoped
                require(
                    not asset["hidden"] and len(files) == 1,
                    "MOVE_COPY_AMBIGUOUS",
                    "有图片不可见或存在多个原文件副本。请选择唯一的原文件副本。",
                )
                row = files[0]
                path = Path(row["normalized_path"])
                require(
                    path.is_relative_to(Path(row["root"])) and path.is_file() and not has_link(path),
                    "FILE_CHANGED",
                )
                chosen.append(
                    {
                        "asset_id": aid,
                        "file_id": row["file_id"],
                        "revision": row["revision"],
                        "identity": identity(path),
                        "path": str(path),
                    }
                )
        return {"files": chosen}

    @app.post("/api/gallery/transfer")
    def transfer(body: Transfer, request: Request):
        require(os.name == "nt", "WINDOWS_REQUIRED", "原文件剪贴操作需要 Windows。")
        require(bool(body.sources) != bool(body.external), "TRANSFER_INPUT_INVALID")
        require(not body.external or not request.headers.get("origin"), "ORIGIN_REJECTED", status=403)
        args = ("POST", request.url.path, request.headers.get("idempotency-key", ""), request.state.payload)
        with operation_lock(c):
            recover_pending(c)
            if cached := c.store.replay(*args):
                return cached[1]
            # Bind the full batch before publishing its first file. Per-file receipts survive a retry.
            c.store.mutate(args[0], args[1] + "/request", *args[2:], lambda tx: (200, {}))
            total = {"copied": 0, "moved": 0, "skipped": [], "errors": []}
            for index, pick in enumerate(body.sources or body.external):
                item = (args[0], f"{args[1]}/item/{index}", args[2], args[3])
                try:
                    replayed = c.store.replay(*item)
                    result = replayed[1] if replayed else transfer_one(c, body, pick, item)
                except (OSError, PVIError) as exc:
                    # Finish recovery before processing another file. A blocked journal stays visible.
                    recover_pending(c)
                    if replayed := c.store.replay(*item):
                        result = replayed[1]
                    else:
                        code = getattr(exc, "code", "TRANSFER_IO_FAILED")
                        name = Path(pick).name if isinstance(pick, str) else pick.file_id
                        result = c.store.mutate(*item, lambda tx: (200, {"reason": code, "file": name}))[1]
                if "reason" in result:
                    total["errors"].append(result)
                elif "skipped" in result:
                    total["skipped"].append(result["skipped"])
                else:
                    total[result["action"]] += 1
            return c.store.mutate(*args, lambda tx: (200, total))[1]


def transfer_one(c, body, pick, args):
    cut = body.mode == "cut"
    with c.store.read() as tx:
        lib, folder = resolve_folder(c, tx, body)
        roots = {body.library_id: lib["root"]}
        row = None
        if isinstance(pick, str):
            source = Path(pick)
            require(source.is_absolute() and len(source.drive) == 2 and ".." not in source.parts
                    and not source.is_relative_to(c.settings.data_dir)
                    and not has_link(source), "ROOT_POLICY_VIOLATION")
            found = tx.connection.execute(text("""
                SELECT file_id, asset_id, revision FROM asset_files WHERE normalized_path=:p
            """), {"p": path_key(source)}).mappings().all()
            if found:
                require(len(found) == 1, "MOVE_COPY_AMBIGUOUS")
                pick = Source(**dict(found[0]), identity=identity(source))
        if isinstance(pick, Source):
            asset, record = selected_file(c, tx, pick.asset_id, pick)
            source = Path(record["normalized_path"])
            require(source.is_relative_to(c.assets.validate_root(record["root"]))
                    and not has_link(source), "ROOT_POLICY_VIOLATION")
            roots[record["library_id"]] = record["root"]
            row = {"file_id": pick.file_id, "asset_id": pick.asset_id, "revision": pick.revision,
                   "identity": pick.identity, "sha256": asset["sha256"], "library_id": record["library_id"]}
        try:
            leaf = relative_path(source.name)
        except ValueError as exc:
            raise PVIError("TRANSFER_INPUT_INVALID", "原文件名无效。", 422) from exc
        require(leaf == source.name and source.suffix[1:].lower() in EXTENSIONS,
                "UNSUPPORTED_FILE", "仅支持图库图像文件。")
        target = folder / source.name
        target_key = path_key(target)
        occupied = tx.connection.execute(text("""
            SELECT 1 FROM asset_files WHERE library_id=:lib AND normalized_path=:p
        """), {"lib": body.library_id, "p": target_key}).first()
        folder_id = identity(folder)
    if occupied or os.path.lexists(target):
        return c.store.mutate(*args, lambda tx: (200, {"skipped": source.name}))[1]
    if row:
        row.update(source=str(source), target=str(target), target_key=target_key)
    intent = {"folder": str(folder), "create": False, "library_id": body.library_id,
              "roots": roots, "rows": [row] if row else [],
              "destination_state": {"exists": True, "identity": folder_id}}
    result = {"action": "moved" if cut else "copied"}

    def commit(tx):
        validate_catalogue(c, tx, intent)
        if row is None:
            # A scan may have attached a previously unregistered source or claimed this
            # destination while its bytes were being copied. Retry with the new catalogue.
            changed = tx.connection.execute(text("""
                SELECT 1 FROM asset_files WHERE normalized_path=:source OR
                    (library_id=:lib AND normalized_path=:target) LIMIT 1
            """), {"source": path_key(source), "lib": body.library_id, "target": target_key}).first()
            require(not changed, "FILE_REVISION_CONFLICT")
        if cut and row:
            info = target.stat()
            tx.connection.execute(text("""
                UPDATE asset_files SET library_id=:lib, normalized_path=:p, size=:size,
                    mtime_ns=:mtime, last_seen_scan=NULL, revision=revision+1 WHERE file_id=:id
            """), {"lib": body.library_id, "p": target_key, "size": info.st_size,
                   "mtime": info.st_mtime_ns, "id": row["file_id"]})
            c.store.bump(tx, "catalog")
        elif row:
            info = target.stat()
            c.assets.repository.attach_verified_original(tx, body.library_id, target, row["asset_id"],
                                                        (info.st_size, info.st_mtime_ns))
            c.store.bump(tx, catalog_append=True)
        return 200, result

    with directory_guard(source.parent), directory_guard(folder):
        require(identity(folder) == folder_id, "TRANSFER_DESTINATION_CHANGED")
        if row and cut and source.stat().st_dev == folder.stat().st_dev:
            with c.store.write() as tx:
                reserve(c, tx, intent)
            return execute(c, args, intent, commit)[1]
        return staged_transfer(c, args, intent, source, target, cut, row, commit)
