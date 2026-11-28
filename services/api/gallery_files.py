import hashlib
import os
from pathlib import Path

from fastapi import Request
from pydantic import Field
from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.platform.file_safety import directory_guard, has_link


class Rename(StrictModel):
    file_id: str
    revision: int = Field(ge=1)
    identity: str
    name: str = Field(min_length=1, max_length=255)


def identity(path):
    stat = path.stat(follow_symlinks=False)
    return f"{stat.st_dev}:{stat.st_ino}"


def checked_rename(source, destination, expected, digest):
    """Hash and rename the same Windows file handle, with concurrent writes/deletes denied."""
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
    with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), "rb") as stream:
        require(not has_link(source) and identity(source) == expected, "FILE_CHANGED")
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "FILE_CHANGED")
        if source == destination:
            return
        def move_handle(target):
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
                raise PVIError("RENAME_FAILED", "重命名失败，请检查同名文件、占用或目录权限。", 409)

        move_handle(destination)
        if not destination.is_file() or identity(destination) != expected:
            move_handle(source)
            raise PVIError("RENAME_FAILED", "目标文件身份核验失败，已还原文件名。", 409)



def register_gallery_files(app, c, mutate):
    @app.get("/api/assets/{aid}/file-actions")
    def locations(aid: str):
        with c.store.read() as tx:
            asset = c.assets.detail(tx, aid)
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
        return {"files": files}

    @app.post("/api/assets/{aid}/rename-file")
    def rename(aid: str, body: Rename, request: Request):
        require(os.name == "nt", "WINDOWS_REQUIRED")
        try:
            name = relative_path(body.name)
            if "/" in name or not name:
                raise ValueError()
        except ValueError as exc:
            raise PVIError("INVALID_NAME", "请输入同目录下的合法文件名。", 422) from exc
        moved = []

        def write(tx):
            data = c.assets.detail(tx, aid)
            row = next(
                (
                    r
                    for r in data["files"]
                    if r["file_id"] == body.file_id and r["enabled"] and r["status"] == "AVAILABLE"
                ),
                None,
            )
            require(not data["hidden"] and row and row["revision"] == body.revision, "FILE_REVISION_CONFLICT")
            old = Path(row["normalized_path"])
            new = old.with_name(name)
            require(
                old.is_relative_to(Path(row["root"])) and new.suffix.lower() == old.suffix.lower(),
                "INVALID_NAME",
                "请保留原扩展名。",
            )
            require(path_key(old) != path_key(new), "INVALID_NAME", "新旧文件名相同或仅大小写不同。")
            with directory_guard(old.parent):
                require(not has_link(old) and not has_link(new), "ROOT_POLICY_VIOLATION")
                require(
                    not tx.connection.execute(
                        text("SELECT 1 FROM asset_files WHERE library_id=:lib AND normalized_path=:path"),
                        {"lib": row["library_id"], "path": path_key(new)},
                    ).scalar(),
                    "NAME_CONFLICT",
                    "此名称已有登记。",
                )
                source = old if old.exists() else new
                require(source.is_file() and identity(source) == body.identity, "FILE_CHANGED")
                if source == old:
                    require(not new.exists(), "NAME_CONFLICT", "同目录已有同名文件。")
                checked_rename(source, new, body.identity, data["sha256"])
                if source == old:
                    moved.append((old, new))
                tx.connection.execute(
                    text("UPDATE asset_files SET normalized_path=:p,revision=revision+1 WHERE file_id=:id"),
                    {"p": path_key(new), "id": body.file_id},
                )
                c.store.bump(tx, "catalog")
                c.store.audit(tx, "assets.rename", aid, {"file_id": body.file_id})
                return 200, {"asset_id": aid, "file_id": body.file_id, "name": name}

        try:
            return mutate(request, write)
        except Exception:
            for old, new in moved:
                with directory_guard(old.parent):
                    if not old.exists() and new.is_file() and identity(new) == body.identity:
                        new.rename(old)
            raise
