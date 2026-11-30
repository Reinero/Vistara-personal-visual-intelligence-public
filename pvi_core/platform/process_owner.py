"""Windows child process lifetime and memory budgets."""


class WindowsOwner:
    """Terminate an isolated child on process death, including a forced worker exit."""

    def __init__(self, process, *, memory_limit=None):
        import ctypes as c
        from ctypes import wintypes as w

        class Basic(c.Structure):
            _fields_ = [
                ("per_process", c.c_int64),
                ("per_job", c.c_int64),
                ("flags", w.DWORD),
                ("minimum", c.c_size_t),
                ("maximum", c.c_size_t),
                ("limit", w.DWORD),
                ("affinity", c.c_size_t),
                ("priority", w.DWORD),
                ("scheduling", w.DWORD),
            ]

        class Extended(c.Structure):
            _fields_ = [("basic", Basic), ("io", c.c_uint64 * 6), ("memory", c.c_size_t * 4)]

        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = (w.LPVOID, w.LPCWSTR)
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
        kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
        kernel.CloseHandle.argtypes = (w.HANDLE,)
        handle = kernel.CreateJobObjectW(None, None)
        if not handle:
            raise c.WinError(c.get_last_error())
        info = Extended()
        info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if memory_limit is not None:
            info.basic.flags |= 0x200  # JOB_OBJECT_LIMIT_JOB_MEMORY
            info.memory[1] = memory_limit
        if not kernel.SetInformationJobObject(handle, 9, c.byref(info), c.sizeof(info)) or not (
            kernel.AssignProcessToJobObject(handle, int(process._handle))
        ):
            error = c.get_last_error()
            kernel.CloseHandle(handle)
            raise c.WinError(error)
        self.close = lambda: kernel.CloseHandle(handle)
