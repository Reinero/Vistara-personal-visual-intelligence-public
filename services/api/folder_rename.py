"""Recover an interrupted directory rename from a previous release."""

import ctypes
import json
import os
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock
from sqlalchemy import text

from pvi_core.assets.adapters.file_mutations import identity, rename_handle
from pvi_core.kernel.tag_types import require
from pvi_core.platform.file_safety import directory_guard, has_link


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


def recover_interrupted_folder_rename(c):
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
