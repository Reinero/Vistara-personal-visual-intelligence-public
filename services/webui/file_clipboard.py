"""Local Windows file clipboard using native, non-serialized formats."""

import ctypes as ct
import os
import struct
from contextlib import contextmanager
from ctypes import wintypes as win
from time import sleep

CF_HDROP = 15
DROPEFFECT_MOVE = 2
PREFERRED = "Preferred DropEffect"
SELECTION = "Vistara.Paste.Selection"


def function(dll, name, result, *arguments):
    call = getattr(dll, name)
    call.argtypes = arguments
    call.restype = result
    return call


@contextmanager
def clipboard(user, owner):
    open_clipboard = function(user, "OpenClipboard", win.BOOL, win.HWND)
    close_clipboard = function(user, "CloseClipboard", win.BOOL)
    for _ in range(6):
        if open_clipboard(owner):
            break
        sleep(0.05)
    else:
        raise OSError("Windows clipboard busy")
    try:
        yield
    finally:
        close_clipboard()


def publish(user, kernel, format_id, data):
    allocate = function(kernel, "GlobalAlloc", win.HGLOBAL, win.UINT, ct.c_size_t)
    lock = function(kernel, "GlobalLock", ct.c_void_p, win.HGLOBAL)
    unlock = function(kernel, "GlobalUnlock", win.BOOL, win.HGLOBAL)
    free = function(kernel, "GlobalFree", win.HGLOBAL, win.HGLOBAL)
    put = function(user, "SetClipboardData", win.HANDLE, win.UINT, win.HANDLE)
    handle = allocate(0x42, len(data))
    if not handle:
        raise OSError("Clipboard allocation failed")
    try:
        ptr = lock(handle)
        if not ptr:
            raise OSError("Clipboard buffer unavailable")
        try:
            ct.memmove(ptr, data, len(data))
        finally:
            unlock(handle)
        if not put(format_id, handle):
            raise OSError("Windows file clipboard write failed")
    except BaseException:
        free(handle)
        raise


def contents(kernel, handle, maximum):
    size = function(kernel, "GlobalSize", ct.c_size_t, win.HGLOBAL)
    lock = function(kernel, "GlobalLock", ct.c_void_p, win.HGLOBAL)
    unlock = function(kernel, "GlobalUnlock", win.BOOL, win.HGLOBAL)
    if not handle or not 0 < size(handle) <= maximum:
        return b""
    ptr = lock(handle)
    if not ptr:
        return b""
    try:
        return ct.string_at(ptr, size(handle))
    finally:
        unlock(handle)


def access_clipboard(action, *, paths=(), mode="copy", marker=""):
    if os.name != "nt":
        raise OSError("Windows file clipboard unavailable")
    user, kernel = ct.WinDLL("user32"), ct.WinDLL("kernel32")
    register = function(user, "RegisterClipboardFormatW", win.UINT, win.LPCWSTR)
    preferred, selection = register(PREFERRED), register(SELECTION)
    if not preferred or not selection:
        raise OSError("Windows file clipboard formats unavailable")
    if action == "write":
        create = function(
            user,
            "CreateWindowExW",
            win.HWND,
            win.DWORD,
            win.LPCWSTR,
            win.LPCWSTR,
            win.DWORD,
            ct.c_int,
            ct.c_int,
            ct.c_int,
            ct.c_int,
            win.HWND,
            win.HMENU,
            win.HINSTANCE,
            ct.c_void_p,
        )
        destroy = function(user, "DestroyWindow", win.BOOL, win.HWND)
        empty = function(user, "EmptyClipboard", win.BOOL)
        owner = create(0, "STATIC", None, 0, 0, 0, 0, 0, win.HWND(-3), None, None, None)
        if not owner:
            raise OSError("Cannot create clipboard owner")
        try:
            with clipboard(user, owner):
                if not empty():
                    raise OSError("Cannot claim clipboard")
                drop = ("\0".join(paths) + "\0\0").encode("utf-16-le")
                try:
                    publish(
                        user, kernel, preferred, struct.pack("<I", DROPEFFECT_MOVE if mode == "cut" else 1)
                    )
                    publish(user, kernel, selection, marker.encode("ascii") + b"\0")
                    publish(user, kernel, CF_HDROP, struct.pack("<IiiII", 20, 0, 0, 0, 1) + drop)
                except BaseException:
                    empty()
                    raise
            return {"ok": True}
        finally:
            destroy(owner)
    get = function(user, "GetClipboardData", win.HANDLE, win.UINT)
    shell = ct.WinDLL("shell32")
    query = function(shell, "DragQueryFileW", win.UINT, win.HANDLE, win.UINT, win.LPWSTR, win.UINT)
    with clipboard(user, None):
        drop = get(CF_HDROP)
        if not drop:
            return {"paths": [], "mode": "copy", "marker": None}
        count = query(drop, 0xFFFFFFFF, None, 0)
        if count > 2000:
            raise ValueError("At most 2000 files per paste")
        sources = []
        for i in range(count):
            length = query(drop, i, None, 0)
            buffer = ct.create_unicode_buffer(length + 1)
            if query(drop, i, buffer, len(buffer)) == length and length:
                sources.append(buffer.value)
        effect = contents(kernel, get(preferred), 64)[:4]
        value = contents(kernel, get(selection), 64).split(b"\0", 1)[0].decode("ascii", "ignore")
        return {
            "paths": sources,
            "mode": "cut" if int.from_bytes(effect, "little") & DROPEFFECT_MOVE else "copy",
            "marker": value or None,
        }
