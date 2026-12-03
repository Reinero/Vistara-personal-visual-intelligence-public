"""Windows directory notifications. Events are hints, never catalog mutations."""

import ctypes
import struct
from ctypes import wintypes

FILE_LIST_DIRECTORY = 1
FILE_SHARE_ALL = 7
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OVERLAPPED = 0x40000000
WATCH_CHANGES = 0x01 | 0x02 | 0x04 | 0x08 | 0x10
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
ERROR_IO_PENDING = 997
ERROR_NOTIFY_ENUM_DIR = 1022


class Overlapped(ctypes.Structure):
    _fields_ = [
        ("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
        ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD), ("event", wintypes.HANDLE),
    ]


def record_paths(data):
    offset = 0
    paths = []
    while len(data) - offset >= 12:
        following, _, size = struct.unpack_from("<III", data, offset)
        end = offset + 12 + size
        if size == 0 or size % 2 or end > len(data):
            break
        try:
            paths.append(data[offset + 12:end].decode("utf-16-le"))
        except UnicodeDecodeError:
            break
        if following == 0:
            return paths
        if following < 12 + size:
            break
        offset += following
    return None


def watch_directory(root, stopping, notify):
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    api.CreateEventW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.ResetEvent.argtypes = [wintypes.HANDLE]
    api.ReadDirectoryChangesW.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        ctypes.c_void_p, ctypes.POINTER(Overlapped), ctypes.c_void_p,
    ]
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.GetOverlappedResult.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(Overlapped), ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
    ]
    api.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(Overlapped)]

    directory = api.CreateFileW(str(root), FILE_LIST_DIRECTORY, FILE_SHARE_ALL, None, OPEN_EXISTING,
                                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED, None)
    if directory == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    event = None
    pending = False
    size = wintypes.DWORD()
    try:
        event = api.CreateEventW(None, True, False, None)
        if not event:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(64 * 1024)
        first = True
        while not stopping.is_set():
            api.ResetEvent(event)
            request = Overlapped(event=event)
            if not api.ReadDirectoryChangesW(directory, buffer, len(buffer), True, WATCH_CHANGES,
                                            None, ctypes.byref(request), None):
                error = ctypes.get_last_error()
                if error == ERROR_NOTIFY_ENUM_DIR:
                    notify(None)
                    stopping.wait(0.25)
                    continue
                if error != ERROR_IO_PENDING:
                    raise ctypes.WinError(error)
            pending = True
            if first:
                notify(())  # The handle is armed before startup reconciliation or test writes.
                first = False
            while not stopping.is_set():
                result = api.WaitForSingleObject(event, 250)
                if result == WAIT_TIMEOUT:
                    continue
                if result != WAIT_OBJECT_0:
                    raise ctypes.WinError(ctypes.get_last_error())
                complete = api.GetOverlappedResult(directory, ctypes.byref(request), ctypes.byref(size), False)
                pending = False
                if not complete and ctypes.get_last_error() != ERROR_NOTIFY_ENUM_DIR:
                    raise ctypes.WinError(ctypes.get_last_error())
                notify(record_paths(buffer.raw[:size.value]) if complete and size.value else None)
                break
    finally:
        if pending:
            api.CancelIoEx(directory, ctypes.byref(request))
            api.GetOverlappedResult(directory, ctypes.byref(request), ctypes.byref(size), True)
        if event:
            api.CloseHandle(event)
        api.CloseHandle(directory)
