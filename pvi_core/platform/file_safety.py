"""Shared local filesystem boundary; no asset/model semantics."""

import ctypes
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError


def path_key(path: Path) -> str:
    return os.path.normcase(str(path.absolute()))


def has_link(path: Path) -> bool:
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            return True
    return False


def check_case_sensitive(root: Path):
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(root), 0, 7, None, 3, 0x02000000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise PVIError("PATH_UNREADABLE", "Cannot inspect directory attributes", 422)
    try:
        flags = wintypes.DWORD()
        if (
            kernel.GetFileInformationByHandleEx(handle, 23, ctypes.byref(flags), ctypes.sizeof(flags))
            and flags.value & 1
        ):
            raise PVIError(
                "CASE_SENSITIVE_ROOT_UNSUPPORTED", "Case-sensitive directories are not supported", 422
            )
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def directory_guard(path, *, delete_access=False):
    """Windows: pin every directory against rename/reparse replacement during IO."""
    handles = []
    api = None
    try:
        require(not has_link(path), "ROOT_POLICY_VIOLATION")
        if os.name == "nt":
            from ctypes import wintypes

            api = ctypes.WinDLL("kernel32", use_last_error=True)
            api.CreateFileW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            api.CreateFileW.restype = wintypes.HANDLE
            api.CloseHandle.argtypes = [wintypes.HANDLE]
            api.GetFileInformationByHandleEx.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            for parent in reversed((path, *path.parents)):
                access = 0x10080 if delete_access and parent == path else 0x80
                handle = api.CreateFileW(str(parent), access, 3, None, 3, 0x02200000, None)
                require(handle != wintypes.HANDLE(-1).value, "PATH_UNREADABLE")
                handles.append(handle)
                attributes = (wintypes.DWORD * 2)()
                require(
                    api.GetFileInformationByHandleEx(handle, 9, attributes, ctypes.sizeof(attributes))
                    and not attributes[0] & 0x400,
                    "ROOT_POLICY_VIOLATION",
                )
        require(not has_link(path), "ROOT_POLICY_VIOLATION")
        check_case_sensitive(path)
        yield (api, handles[-1]) if delete_access else None
    finally:
        if api:
            for handle in reversed(handles):
                api.CloseHandle(handle)
