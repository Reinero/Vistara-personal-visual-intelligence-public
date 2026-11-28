"""Windows host commit headroom, separate from available physical RAM."""

import ctypes
import sys
from ctypes import wintypes
from functools import cache


class PerformanceInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        *((name, ctypes.c_size_t) for name in (
            "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal", "PhysicalAvailable", "SystemCache",
            "KernelTotal", "KernelPaged", "KernelNonpaged", "PageSize",
        )),
        *((name, wintypes.DWORD) for name in ("HandleCount", "ProcessCount", "ThreadCount")),
    ]


@cache
def _performance_info():
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetPerformanceInfo.argtypes = [ctypes.POINTER(PerformanceInfo), wintypes.DWORD]
    psapi.GetPerformanceInfo.restype = wintypes.BOOL
    return psapi.GetPerformanceInfo


def commit_headroom():
    """Report remaining committed bytes at the current paging-file limit, if available."""
    if sys.platform != "win32":
        return None
    info = PerformanceInfo()
    try:
        if not _performance_info()(ctypes.byref(info), ctypes.sizeof(info)):
            return None
    except OSError:
        return None
    return max(0, info.CommitLimit - info.CommitTotal) * info.PageSize
