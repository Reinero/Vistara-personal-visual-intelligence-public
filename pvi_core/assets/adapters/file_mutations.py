"""Identity-checked Windows operations on original files."""

import hashlib
import os
from contextlib import contextmanager

from pvi_core.assets.adapters.files import path_key
from pvi_core.assets.adapters.scope_files import final_path
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link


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
def checked_file(source, expected, digest, *, delete_access=True):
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
    handle = create(str(source), 0x80010000 if delete_access else 0x80000000, 1, None, 3, 0x00200000, None)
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


def require_single_stream(handle):
    """A byte-copy transfer cannot discard NTFS alternate data streams."""
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    volume = api.GetVolumeInformationByHandleW
    volume.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, ctypes.c_void_p,
                       ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    volume.restype = wintypes.BOOL
    flags = wintypes.DWORD()
    require(volume(handle, None, 0, None, None, ctypes.byref(flags), None, 0), "FILE_CHANGED")
    if flags.value & 0x40000:  # FILE_NAMED_STREAMS
        query = api.GetFileInformationByHandleEx
        query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        query.restype = wintypes.BOOL
        info = ctypes.create_string_buffer(4096)
        # A single FILE_STREAM_INFO record has NextEntryOffset == 0.
        require(query(handle, 7, info, len(info)) and info.raw[:4] == bytes(4),
                "TRANSFER_EXTRA_STREAMS", "无法无损复制附加数据流，已保留原文件。")


def checked_delete(source, expected, digest, *, single_stream=False):
    import ctypes
    from ctypes import wintypes

    with checked_file(source, expected, digest) as (api, handle):
        if single_stream:
            require_single_stream(handle)
        change = api.SetFileInformationByHandle
        change.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        delete = ctypes.c_ubyte(1)
        if not change(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
            raise PVIError("DELETE_FAILED", "无法删除原文件，请检查文件占用或目录权限。", 409)
