import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import Field
from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.assets.adapters.scope_files import final_path
from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.people_move_reservation import file_reserved, require_unreserved_file
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.platform.file_safety import directory_guard, has_link


class FileSelection(StrictModel):
    file_id: str
    revision: int = Field(ge=1)
    identity: str


class Rename(FileSelection):
    name: str = Field(min_length=1, max_length=255)


class Delete(FileSelection):
    permanent: Literal[True]


def identity(path):
    stat = path.stat(follow_symlinks=False)
    return f"{stat.st_dev}:{stat.st_ino}"


def rename_handle(api, handle, target):
    import ctypes
    from ctypes import wintypes

    encoded = str(target).encode("utf-16-le")

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD),
            ("root", wintypes.HANDLE),
            ("length", wintypes.DWORD),
            ("name", ctypes.c_byte * (len(encoded) + 2)),
        ]

    info = RenameInfo()
    info.length = len(encoded)
    ctypes.memmove(ctypes.addressof(info) + RenameInfo.name.offset, encoded, len(encoded))
    change = api.SetFileInformationByHandle
    change.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    if not change(handle, 3, ctypes.byref(info), ctypes.sizeof(info)):
        raise PVIError("RENAME_FAILED", "重命名失败，请检查同名项目、占用或目录权限。", 409)


@contextmanager
def checked_file(source, expected, digest):
    """Hold the verified Windows file open against concurrent writes and deletes."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    create = api.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    handle = create(str(source), 0x80010000, 1, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise PVIError("FILE_BUSY", "文件正在使用或不可访问。", 409)
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        api.CloseHandle(handle)
        raise
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            not has_link(source) and path_key(final_path(stream)) == path_key(source)
            and f"{info.st_dev}:{info.st_ino}" == expected and identity(source) == expected,
            "FILE_CHANGED",
        )
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "FILE_CHANGED")
        yield api, handle


def checked_rename(source, destination, expected, digest):
    with checked_file(source, expected, digest) as (api, handle):
        if source == destination:
            return
        rename_handle(api, handle, destination)
        if not destination.is_file() or identity(destination) != expected:
            rename_handle(api, handle, source)
            raise PVIError("RENAME_FAILED", "目标文件身份核验失败，已还原文件名。", 409)


def checked_delete(source, expected, digest):
    import ctypes
    from ctypes import wintypes

    with checked_file(source, expected, digest) as (api, handle):
        change = api.SetFileInformationByHandle
        change.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        delete = ctypes.c_ubyte(1)
        if not change(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
            raise PVIError("DELETE_FAILED", "无法删除原文件，请检查文件占用或目录权限。", 409)


def selected_file(c, tx, aid, body):
    asset = c.assets.detail(tx, aid)
    row = next(
        (f for f in asset["files"] if f["file_id"] == body.file_id and f["enabled"] and f["status"] == "AVAILABLE"),
        None,
    )
    require(not asset["hidden"] and row and row["revision"] == body.revision, "FILE_REVISION_CONFLICT")
    return asset, row


def register_gallery_files(app, c, mutate):
    from services.api.local_file_moves import (
        execute,
        operation_lock,
        recover_pending,
        register_recovery,
        reserve,
        validate_catalogue,
    )

    register_recovery(c)

    @app.post("/api/assets/{aid}/delete-file")
    def delete(aid: str, body: Delete, request: Request):
        require(os.name == "nt", "WINDOWS_REQUIRED")

        def write(tx):
            require_unreserved_file(tx, body.file_id)
            asset, row = selected_file(c, tx, aid, body)
            require(not c.jobs.busy(tx, row["library_id"]), "LIBRARY_BUSY", "请等待此合集扫描结束后再删除。")
            source = Path(row["normalized_path"])
            root = c.assets.validate_root(row["root"])
            require(source.is_relative_to(root) and source != root, "ROOT_POLICY_VIOLATION")
            with directory_guard(source.parent):
                require(not has_link(source), "ROOT_POLICY_VIOLATION")
                checked_delete(source, body.identity, asset["sha256"])
            tx.connection.execute(
                text("UPDATE asset_files SET status='MISSING',error_code=NULL,revision=revision+1 WHERE file_id=:id"),
                {"id": body.file_id},
            )
            c.store.bump(tx, "catalog")
            c.store.audit(tx, "assets.delete_file", aid, {"file_id": body.file_id})
            available = any(f["file_id"] != body.file_id and f["enabled"] and f["status"] == "AVAILABLE"
                            for f in asset["files"])
            return 200, {"asset_id": aid, "file_id": body.file_id, "available": available}

        return mutate(request, write)

    @app.get("/api/assets/{aid}/file-actions")
    def locations(aid: str):
        from pvi_core.assets.adapters.digikam_ratings import source_ratings
        from pvi_core.workflows.digikam_import import source_comments

        with c.store.read() as tx:
            asset = c.assets.detail(tx, aid)
            ratings = source_ratings(tx, aid)
            comments = source_comments(tx, aid)
        require(not asset["hidden"], "NOT_FOUND", status=404)
        files = []
        for row in asset["files"]:
            path = Path(row["normalized_path"])
            if row["enabled"] and row["status"] == "AVAILABLE" and not has_link(path) and path.is_file():
                files.append(
                    {
                        **{k: row[k] for k in ("file_id", "revision")},
                        "path": str(path),
                        "identity": identity(path),
                    }
                )
        if not files:
            with c.store.read() as tx:
                recovering = any(file_reserved(tx, row["file_id"]) for row in asset["files"])
            require(not recovering, "PEOPLE_MOVE_BUSY", "原图正在改名、移动或恢复，请稍后刷新。")
        return {"files": files, "digikam_ratings": ratings, "digikam_comments": comments}

    @app.post("/api/assets/{aid}/rename-file")
    def rename(aid: str, body: Rename, request: Request):
        require(os.name == "nt", "WINDOWS_REQUIRED")
        try:
            name = relative_path(body.name)
            if "/" in name or not name:
                raise ValueError()
        except ValueError as exc:
            raise PVIError("INVALID_NAME", "请输入同目录下的合法文件名。", 422) from exc
        key = request.headers.get("idempotency-key", "")
        require(bool(key) and len(key) <= 128, "IDEMPOTENCY_KEY_REQUIRED", "缺少有效的操作标识。", 422)
        args = (request.method, request.url.path, key, request.state.payload)
        with operation_lock(c):
            replayed = c.store.replay(*args)
            if replayed:
                status, result = replayed
                return JSONResponse(result, status_code=status)
            recover_pending(c)
            with c.store.read() as tx:
                asset, row = selected_file(c, tx, aid, body)
                library_id = row["library_id"]
                old = Path(row["normalized_path"])
                new = old.with_name(name)
                require(old.is_relative_to(Path(row["root"])) and new.suffix.lower() == old.suffix.lower(),
                        "INVALID_NAME", "请保留原扩展名。")
                require(path_key(old) != path_key(new), "INVALID_NAME", "新旧文件名相同或仅大小写不同。")
                occupied = tx.connection.execute(
                    text("SELECT 1 FROM asset_files WHERE library_id=:lib AND normalized_path=:path"),
                    {"lib": library_id, "path": path_key(new)},
                ).scalar()
                require(not occupied, "NAME_CONFLICT", "此名称已有登记。")
            require(not has_link(old) and not has_link(new), "ROOT_POLICY_VIOLATION")
            require(not (old.exists() and new.exists()), "NAME_CONFLICT", "同目录已有同名文件。")
            intent = {
                "folder": str(old.parent), "create": False, "library_id": library_id,
                "roots": {library_id: row["root"]},
                "rows": [{
                    "file_id": body.file_id, "asset_id": aid, "library_id": library_id,
                    "revision": body.revision, "sha256": asset["sha256"], "identity": body.identity,
                    "source": str(old), "target": str(new), "target_key": path_key(new),
                }],
            }
            with c.store.write() as tx:
                reserve(c, tx, intent, conflict_code="FILE_REVISION_CONFLICT")

            def finalize(tx):
                validate_catalogue(c, tx, intent, conflict_code="FILE_REVISION_CONFLICT")
                tx.connection.execute(
                    text("UPDATE asset_files SET normalized_path=:path,revision=revision+1 WHERE file_id=:id"),
                    {"path": path_key(new), "id": body.file_id},
                )
                c.store.bump(tx, "catalog")
                c.store.audit(tx, "assets.rename", aid, {"file_id": body.file_id})
                return 200, {"asset_id": aid, "file_id": body.file_id, "name": name}

            status, result = execute(c, args, intent, finalize)
            return JSONResponse(result, status_code=status)
