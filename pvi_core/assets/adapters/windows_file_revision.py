"""Read change-journal evidence from an already verified Windows path."""

import ctypes
import os
import struct
from contextlib import contextmanager
from ctypes import wintypes

from pvi_core.kernel.tag_types import require

FSCTL_QUERY_USN_JOURNAL = 0x900F4
FSCTL_READ_FILE_USN_DATA = 0x900EB


class Journal:
    def __init__(self, api, volume):
        self.api, self.volume = api, volume
        self.state = self.query()

    def control(self, handle, code, request=None):
        output = ctypes.create_string_buffer(1024)
        written = wintypes.DWORD()
        ok = self.api.DeviceIoControl(handle, code, request, len(request) if request else 0,
                                      output, len(output), ctypes.byref(written), None)
        return output.raw[:written.value] if ok else b""

    def query(self):
        data = self.control(self.volume, FSCTL_QUERY_USN_JOURNAL)
        if len(data) < 32:
            return None
        return struct.unpack_from("<Q", data)[0], struct.unpack_from("<q", data, 24)[0]

    def revision(self, stream):
        import msvcrt

        if self.state is None:
            return None
        data = self.control(msvcrt.get_osfhandle(stream.fileno()), FSCTL_READ_FILE_USN_DATA, struct.pack("<HH", 2, 3))
        if len(data) < 8:
            return None
        length, version, _ = struct.unpack_from("<IHH", data)
        offset = {2: 24, 3: 40}.get(version)
        if offset is None or not offset + 8 <= length <= len(data):
            return None
        sequence = struct.unpack_from("<q", data, offset)[0]
        journal, lowest = self.state
        return (journal, sequence) if sequence > 0 and sequence >= lowest else None

    def check(self):
        if self.state is not None:
            require(self.query() == self.state, "COLLECTION_PREVIEW_STALE", "磁盘变更日志已变化，请重新预览。")


@contextmanager
def open_journal(root, enabled):
    if os.name != "nt" or not enabled or len(root.drive) != 2:
        yield None
        return
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    api.CreateFileW.restype = wintypes.HANDLE
    api.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    volume = api.CreateFileW("\\\\.\\" + root.drive, 0x80000000, 7, None, 3, 0, None)
    if volume == wintypes.HANDLE(-1).value:
        yield None
        return
    try:
        journal = Journal(api, volume)
        yield journal if journal.state is not None else None
    finally:
        api.CloseHandle(volume)
