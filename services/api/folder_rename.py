"""Rename a registered source directory without changing asset identities."""

import ctypes
import json
import os
from contextlib import contextmanager
from pathlib import Path

from fastapi import Query, Request
from filelock import FileLock, Timeout
from pydantic import Field, field_validator
from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.platform.file_safety import directory_guard, has_link
from services.api.gallery_files import identity, rename_handle


class RenameFolder(StrictModel):
    directory: str = Field(max_length=1024)
    name: str = Field(min_length=1, max_length=255)
    library_revision: int = Field(ge=1)
    identity: str = Field(pattern=r"^\d+:\d+$")

    _path = field_validator("directory")(relative_path)


def folder_identity(path):
    if has_link(path) or not path.is_dir():
        return None
    try:
        return identity(path)
    except FileNotFoundError:
        return None


def move_directory(source, target, expected):
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    create = api.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    # Open the actual directory, deny concurrent deletion, and rename without replacement.
    with directory_guard(source.parent):
        handle = create(str(source), 0x10080, 3, None, 3, 0x02200000, None)
        require(handle != wintypes.HANDLE(-1).value, "FOLDER_BUSY", "目录正在使用或不可访问。")
        try:
            require(folder_identity(source) == expected, "FOLDER_CHANGED", "目录已变化，请刷新后重试。")
            rename_handle(api, handle, target)
        finally:
            api.CloseHandle(handle)


def register_folder_rename(app, c, mutate):
    journal = c.settings.data_dir / "runtime/folder-rename.json"

    @contextmanager
    def rename_lock():
        journal.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(journal.with_suffix(".lock")), timeout=0):
            yield

    def recover():
        if not journal.exists():
            return
        entry = json.loads(journal.read_text(encoding="utf-8"))
        with c.store.read() as tx:
            committed = tx.connection.execute(
                text("SELECT 1 FROM operation_receipts WHERE method='POST' AND path=:path AND key=:key"),
                {"path": entry["route"], "key": entry["operation"]},
            ).scalar()
        if not committed:
            source, target = Path(entry["source"]), Path(entry["target"])
            expected = entry["identity"]
            require(source.is_absolute() and source.parent == target.parent,
                    "FOLDER_RECOVERY_REQUIRED", "上次重命名的目录记录无效。")
            if folder_identity(source) != expected:
                require(folder_identity(target) == expected, "FOLDER_RECOVERY_REQUIRED",
                        "上次重命名中断，目录位置已变化，需要核对原目录。")
                move_directory(target, source, expected)
        journal.unlink()

    if os.name == "nt" and journal.exists():
        with rename_lock():
            recover()

    def lookup(tx, library_id, directory):
        lib = c.assets.library(tx, library_id)
        require(lib["enabled"], "LIBRARY_DISABLED", "合集已停用。")
        root = c.assets.validate_root(lib["root"])
        old = root / directory
        require(old.parent != old, "INVALID_NAME", "不能重命名卷根目录。", status=422)
        token = folder_identity(old)
        require(token, "FOLDER_CHANGED", "目录不可用或已变化，请刷新。", status=409)
        return lib, old, token

    @app.get("/api/libraries/{library_id}/folder-rename")
    def info(library_id: str, directory: str = Query("", max_length=1024)):
        require(os.name == "nt", "WINDOWS_REQUIRED")
        try:
            directory = relative_path(directory)
        except ValueError as exc:
            raise PVIError("INVALID_NAME", "目录范围无效。", 422) from exc
        with c.store.read() as tx:
            lib, old, token = lookup(tx, library_id, directory)
        return {"library_revision": lib["revision"], "name": old.resolve().name, "identity": token,
                "path": str(old)}

    @app.post("/api/libraries/{library_id}/folder-rename")
    def rename(library_id: str, body: RenameFolder, request: Request):
        require(os.name == "nt", "WINDOWS_REQUIRED")
        try:
            name = relative_path(body.name)
            if not name or "/" in name:
                raise ValueError()
        except ValueError as exc:
            raise PVIError("INVALID_NAME", "请输入一个合法的目录名称。", 422) from exc

        def write(tx):
            lib, old, token = lookup(tx, library_id, body.directory)
            require(lib["revision"] == body.library_revision and token == body.identity, "FOLDER_CHANGED",
                    "目录或合集已变化，请重新打开重命名。")
            scanning = tx.connection.execute(text("""
                SELECT 1 FROM jobs j WHERE j.state IN ('QUEUED','RUNNING')
                  AND (j.library_id=:lib OR j.kind IN ('people.scan','workflows.tags.predict'))
                  AND NOT EXISTS (SELECT 1 FROM app_state WHERE name='tag-scan-held:'||j.job_id)
                LIMIT 1
            """), {"lib": library_id}).scalar()
            require(not scanning, "LIBRARY_BUSY", "请等待当前入库、标签或人物扫描结束后再重命名。")
            new = old.with_name(name)
            require(path_key(old) != path_key(new), "INVALID_NAME", "请输入不同的目录名。", status=422)
            require(not os.path.lexists(new), "NAME_CONFLICT", "同目录已有同名项目。")
            previous, updated = path_key(old) + os.sep, path_key(new) + os.sep
            require(not tx.connection.execute(text(
                "SELECT 1 FROM asset_files WHERE library_id=:lib "
                "AND substr(normalized_path,1,length(:new))=:new LIMIT 1"
            ), {"lib": library_id, "new": updated}).scalar(), "NAME_CONFLICT", "新路径已有图库登记。")
            if not body.directory:
                target = Path(path_key(new))
                others = tx.connection.execute(text(
                    "SELECT root_key,retired_at FROM libraries WHERE library_id<>:lib"
                ), {"lib": library_id}).all()
                require(not any(
                    target == Path(row.root_key) or (not row.retired_at and
                    (target.is_relative_to(Path(row.root_key)) or Path(row.root_key).is_relative_to(target)))
                    for row in others
                ), "NAME_CONFLICT", "新目录与其他合集登记重叠。")

            entry = {"source": str(old), "target": str(new), "identity": token,
                     "route": request.url.path, "operation": request.headers["idempotency-key"]}
            temporary = journal.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(entry, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, journal)
            move_directory(old, new, token)
            files = tx.connection.execute(text(
                "UPDATE asset_files SET normalized_path=:new||substr(normalized_path,length(:old)+1),"
                "revision=revision+1,last_seen_scan=NULL WHERE library_id=:lib "
                "AND substr(normalized_path,1,length(:old))=:old"
            ), {"lib": library_id, "old": previous, "new": updated}).rowcount
            tx.connection.execute(text(
                "UPDATE libraries SET root=:root,root_key=:key,display_name=:name,"
                "revision=revision+1 WHERE library_id=:lib"
            ), {"lib": library_id, "root": lib["root"] if body.directory else str(new),
                "key": lib["root_key"] if body.directory else path_key(new),
                "name": lib["display_name"] if body.directory else name})
            c.store.bump(tx)
            directory = (Path(path_key(new)).relative_to(Path(path_key(Path(lib["root"])))).as_posix()
                         if body.directory else "")
            c.store.audit(tx, "assets.folder_rename", library_id,
                          {"directory": body.directory, "renamed_directory": directory, "files": files})
            return 200, {"library_id": library_id, "directory": directory, "name": name,
                         "path": str(new), "files": files}

        try:
            with rename_lock():
                recover()
                try:
                    return mutate(request, write)
                finally:
                    recover()
        except Timeout as exc:
            raise PVIError("FOLDER_BUSY", "另一个目录重命名正在进行，请稍后重试。", 409) from exc
        except OSError as exc:
            raise PVIError("RENAME_FAILED", "无法重命名目录，请检查路径、占用或目录权限。", 409) from exc
