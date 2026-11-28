"""Sample the owned service tree. The benchmark runner owns the final report."""

import csv
import ctypes
import json
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread

import psutil


def nvidia_reading():
    value = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,uuid,pci.bus_id,memory.used", "--format=csv,noheader,nounits"],
        text=True,
        timeout=2,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    rows = list(csv.reader(value.strip().splitlines(), skipinitialspace=True))
    if len(rows) != 1:
        raise RuntimeError("Expected one NVIDIA GPU for the single-device benchmark: " + value.strip())
    name, uuid, pci, used = (field.strip() for field in rows[0])
    if not uuid.startswith("GPU-"):
        raise RuntimeError(f"NVIDIA GPU UUID unavailable: {name} at {pci}")
    return {"name": name, "uuid": uuid, "pci_bus_id": pci}, int(used)


def gpu_mib():
    return nvidia_reading()[1]


def nvidia_memory():
    value = subprocess.check_output(
        [
            "nvidia-smi",
            "--query-gpu=name,uuid,pci.bus_id,memory.total,memory.used,memory.free",
            "--format=csv,noheader,nounits",
        ],
        text=True,
        timeout=2,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    rows = list(csv.reader(value.strip().splitlines(), skipinitialspace=True))
    if len(rows) != 1:
        raise RuntimeError("Expected one NVIDIA GPU for the single-device benchmark")
    name, uuid, pci, total, used, free = (field.strip() for field in rows[0])
    if not uuid.startswith("GPU-"):
        raise RuntimeError(f"NVIDIA GPU UUID unavailable: {name} at {pci}")
    return {
        "name": name,
        "uuid": uuid,
        "pci_bus_id": pci,
        "total_mib": int(total),
        "used_mib": int(used),
        "free_mib": int(free),
    }


class NvmlMemory:
    """Same device memory.used counter as nvidia-smi, without per-sample process startup."""

    class Memory(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint)] + [
            (name, ctypes.c_ulonglong) for name in ("total", "reserved", "free", "used")
        ]

    @staticmethod
    def check(code):
        if code:
            raise RuntimeError(f"NVML failed: {code}")

    def __init__(self, expected_uuid=None):
        self.expected_uuid = expected_uuid

    def __enter__(self):
        self.dll = ctypes.WinDLL("nvml.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        self.check(self.dll.nvmlInit_v2())
        try:
            self.device = ctypes.c_void_p()
            self.identity, _ = nvidia_reading()
            if self.expected_uuid and self.identity["uuid"] != self.expected_uuid:
                raise RuntimeError("NVML preflight device differs from requested GPU UUID")
            self.check(
                self.dll.nvmlDeviceGetHandleByUUID(
                    self.identity["uuid"].encode("ascii"), ctypes.byref(self.device)
                )
            )
            actual_uuid = ctypes.create_string_buffer(96)
            self.check(self.dll.nvmlDeviceGetUUID(self.device, actual_uuid, len(actual_uuid)))
            if actual_uuid.value.decode("ascii") != self.identity["uuid"]:
                raise RuntimeError("NVML handle UUID differs from the preflight device")
        except BaseException:
            self.dll.nvmlShutdown()
            raise
        return self

    def __exit__(self, *exc):
        self.check(self.dll.nvmlShutdown())

    def __call__(self):
        return self.memory()["mib"]

    def memory(self):
        row = self.Memory()
        row.version = ctypes.sizeof(row) | (2 << 24)
        self.check(self.dll.nvmlDeviceGetMemoryInfo_v2(self.device, ctypes.byref(row)))
        return {"mib": row.used // 2**20, "free_mib": row.free // 2**20, "total_mib": row.total // 2**20}


class RssWriter:
    """Keep slow log I/O off the sampling loop and fail rather than drop a sample."""

    def __init__(self, output, timing, fault):
        self.output, self.timing, self.fault = output, timing, fault
        self.queue = Queue(maxsize=128)
        self.done = Event()
        self.error = None
        self.thread = Thread(target=self._run, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        # Leave time for the GPU thread to join within the caller's 8-second stop window.
        self.thread.join(timeout=3)
        if self.thread.is_alive():
            self.fault.write_text("RSS_WRITER_DRAIN_TIMEOUT", encoding="utf-8")
            raise RuntimeError("RSS writer did not drain")
        self.check()

    def check(self):
        if self.error is not None:
            raise RuntimeError("RSS writer failed") from self.error

    def put(self, row, phases):
        self.check()
        try:
            self.queue.put_nowait((row, phases, time.perf_counter()))
        except Full as exc:
            self.fault.write_text("RSS_WRITER_BACKLOG", encoding="utf-8")
            raise RuntimeError("RSS writer backlog exceeded its limit") from exc

    def _run(self):
        previous_trace = 0.0
        try:
            with (
                self.output.open("x", encoding="utf-8", buffering=65536) as stream,
                self.timing.open("x", encoding="utf-8", buffering=1)
                if self.timing
                else nullcontext() as trace,
            ):
                while not self.done.is_set() or not self.queue.empty():
                    try:
                        row, phases, queued = self.queue.get(timeout=0.1)
                    except Empty:
                        continue
                    started = time.perf_counter()
                    encoded = json.dumps(row) + "\n"
                    encoded_at = time.perf_counter()
                    stream.write(encoded)
                    written = time.perf_counter()
                    stream.flush()
                    flushed = time.perf_counter()
                    if trace is not None:
                        timing = {
                            **phases,
                            "queue_seconds": started - queued,
                            "rss_encode_seconds": encoded_at - started,
                            "rss_write_seconds": written - encoded_at,
                            "rss_flush_seconds": flushed - written,
                            "previous_timing_log_seconds": previous_trace,
                        }
                        print(json.dumps(timing), file=trace)
                        previous_trace = time.perf_counter() - flushed
        except Exception as exc:
            self.error = exc
            self.fault.write_text(f"RSS_WRITER_FAILED: {exc}", encoding="utf-8")


def sample(root, parent, output, gpu, *, rss_timing=False, gpu_uuid=None):
    process = psutil.Process(parent)
    stop = root / "sampler.stop"
    fault = root / "sampler.fault"
    parent_exit_allowed = root / "sampler.parent-exit-allowed"

    def gpu_loop():
        try:
            windows = sys.platform == "win32"
            if gpu_uuid and not windows:
                raise RuntimeError("Explicit GPU UUID sampling requires NVML on Windows")
            source = NvmlMemory(gpu_uuid) if windows else nullcontext(gpu_mib)
            interval = 0.5 if windows else 1.0
            with source as measure, (root / "gpu.jsonl").open("x", encoding="utf-8", buffering=1) as stream:
                while not stop.exists():
                    now = time.monotonic()
                    memory = measure.memory() if windows else {"mib": measure()}
                    print(
                        json.dumps(
                            {
                                "time": time.monotonic(),
                                **memory,
                                **({"uuid": measure.identity["uuid"]} if windows else {}),
                                "source": "nvml" if windows else "nvidia-smi",
                            }
                        ),
                        file=stream,
                    )
                    if memory["mib"] > 12 * 1024:
                        raise RuntimeError("GPU_STOP_LINE")
                    time.sleep(max(0, now + interval - time.monotonic()))
        except Exception as exc:
            fault.write_text(str(exc), encoding="utf-8")

    thread = Thread(target=gpu_loop, daemon=True) if gpu else None
    if thread:
        thread.start()
    known = {}
    timing = root / "rss-timing.jsonl" if rss_timing else None
    previous_at, previous_ready = None, None
    with RssWriter(output, timing, fault) as writer:
        while not stop.exists() and not fault.exists():
            now = time.monotonic()
            started = time.perf_counter() if rss_timing else 0.0
            try:
                if not process.is_running():
                    raise psutil.NoSuchProcess(parent)
                tree = [process, *process.children(recursive=True)]
            except psutil.NoSuchProcess:
                if not parent_exit_allowed.exists():
                    raise
                stop.touch()
                break
            enumerated = time.perf_counter() if rss_timing else 0.0
            rows = []
            for child in tree:
                try:
                    with child.oneshot():
                        identity = (child.pid, child.create_time())
                        if identity not in known:
                            known[identity] = child
                            child.cpu_percent()
                        mem = child.memory_info()
                        rows.append(
                            [
                                *identity,
                                mem.rss,
                                getattr(mem, "peak_wset", None),
                                known[identity].cpu_percent(),
                            ]
                        )
                except psutil.NoSuchProcess:
                    if child.pid == parent:
                        if not parent_exit_allowed.exists():
                            raise
                        stop.touch()
                        break
            if stop.exists():
                break
            collected = time.perf_counter() if rss_timing else 0.0
            row = {
                "time": now,
                "processes": rows,
                "cpu": psutil.cpu_percent(),
                "available_bytes": psutil.virtual_memory().available,
            }
            ready = time.perf_counter() if rss_timing else 0.0
            phases = None
            if rss_timing:
                phases = {
                    "time": now,
                    "enumerate_seconds": enumerated - started,
                    "process_metrics_seconds": collected - enumerated,
                    "system_metrics_seconds": ready - collected,
                    "previous_loop_seconds": started - previous_at if previous_at is not None else None,
                    "previous_loop_remainder_seconds": (
                        started - previous_ready if previous_ready is not None else None
                    ),
                }
                previous_at, previous_ready = started, ready
            writer.put(row, phases)
            if sum(row[2] for row in rows) > 16 * 2**30:
                fault.write_text("RSS_STOP_LINE", encoding="utf-8")
            time.sleep(max(0, now + 0.04 - time.monotonic()))
    if thread:
        thread.join(timeout=4)
    if fault.exists() or (thread and thread.is_alive()):
        raise SystemExit(2)


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    if sys.platform == "win32":
        if "--high-priority" in sys.argv[4:]:
            psutil.Process().nice(psutil.HIGH_PRIORITY_CLASS)
        elif "--above-normal" in sys.argv[4:]:
            psutil.Process().nice(psutil.ABOVE_NORMAL_PRIORITY_CLASS)
    sample(
        directory,
        int(sys.argv[2]),
        directory / "rss.jsonl",
        sys.argv[3] == "pixai",
        rss_timing="--rss-timing" in sys.argv[4:],
        gpu_uuid=next((arg.split("=", 1)[1] for arg in sys.argv[4:] if arg.startswith("--gpu-uuid=")), None),
    )
