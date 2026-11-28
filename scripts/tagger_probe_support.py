"""Fail-closed resource guard for opt-in local probes, not a production scheduler."""

import json
import os
import subprocess
import threading
import time

import psutil


def check(condition, message="Probe invariant failed"):
    if not condition:
        raise RuntimeError(message)


def write_immutable(path, raw):
    if path.exists():
        check(
            path.read_bytes() == raw, "Existing model declaration differs; preserve it and use a new bundle"
        )
    else:
        with path.open("xb") as stream:
            stream.write(raw)


def atomic_report(path, report):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class ProbeMonitor:
    def __init__(self, model, report, output, exit_process=os._exit):
        self.model, self.report, self.output = model, report, output
        self.exit_process = exit_process
        self.stopped = threading.Event()
        self.failed = False
        self.lock = threading.RLock()
        self.stage = ("startup", time.monotonic(), 180)
        self.threads = []
        self.previous_rss = None
        report.update(monitor_version=2, rss_samples=0, gpu_samples=0, rss_max_sample_gap_seconds=0)

    def step(self, name, timeout=180):
        with self.lock:
            self.stage = (name, time.monotonic(), timeout)

    def _rss_sample(self):
        current = time.monotonic()
        rss = psutil.Process().memory_info().rss
        with self.lock:
            self.report["peak_rss_bytes"] = max(self.report["peak_rss_bytes"], rss)
            self.report["rss_samples"] += 1
            if self.previous_rss is not None:
                self.report["rss_max_sample_gap_seconds"] = max(
                    self.report["rss_max_sample_gap_seconds"], current - self.previous_rss
                )
            self.previous_rss = current
            name, since, timeout = self.stage
        if rss > (16 if self.model == "pixai" else 8) * 1024**3 or current - since > timeout:
            self._fail("RESOURCE_STOP", name, 88)

    def _gpu_sample(self):
        result = subprocess.run(
            ["nvidia-smi", "--id=0", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        check(result.returncode == 0, "nvidia-smi failed")
        used = int(result.stdout.strip()) * 1024**2
        check(used >= 0, "Invalid GPU measurement")
        with self.lock:
            self.report["gpu_samples"] += 1
            self.report["gpu_device_sampled_peak_bytes"] = max(
                self.report.get("gpu_device_sampled_peak_bytes", 0), used
            )
        if used > 12 * 1024**3:
            self._fail("RESOURCE_STOP", "gpu", 88)

    def _fail(self, status, reason, code):
        try:
            with self.lock:
                self.failed = True
                self.report.update(status=status, monitor_error=reason)
                atomic_report(self.output, self.report)
        finally:
            # Disk errors must not disable the stop condition.
            self.exit_process(code)

    def _loop(self, sample, interval):
        try:
            while not self.stopped.is_set():
                sample()
                if self.failed or self.stopped.wait(interval):
                    return
        except Exception as exc:
            self._fail("RESOURCE_MONITOR_FAILED", type(exc).__name__, 89)

    def start(self):
        samplers = [(self._rss_sample, 0.02)]
        if self.model == "pixai":
            samplers.append((self._gpu_sample, 1))
        for sample, interval in samplers:
            thread = threading.Thread(target=self._loop, args=(sample, interval), daemon=True)
            self.threads.append(thread)
            thread.start()

    def stop(self):
        self.stopped.set()
        for thread in self.threads:
            thread.join(6)
        check(not any(t.is_alive() for t in self.threads), "Resource monitor did not stop")
        check(not self.failed, "Resource monitor failed")
        check(self.report["rss_samples"] > 0, "No RSS samples")
        if self.model == "pixai":
            check(self.report["gpu_samples"] > 0, "No GPU samples")
