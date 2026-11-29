"""Host-side launcher: no ONNX Runtime or Torch imports in the service process."""

import json
import os
import subprocess
import sys
import sysconfig
import threading
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from uuid import uuid4

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError

ROOT = Path(__file__).resolve().parents[2]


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


class ModelProcesses:
    def __init__(self, settings):
        self.settings = settings
        self.options = settings.model_processes.model_dump()
        self.cache = {}
        self.plan_lock = threading.Lock()

    def command(self, adapter=None):
        # Launch the actual interpreter, avoiding the Windows venv redirector
        # spawning a grandchild before the redirector can be assigned to our job.
        site = sysconfig.get_path("purelib")
        executable = sys._base_executable
        if adapter == "pixai-local-v1":
            config = Path(os.environ.get("PVI_PIXAI_RUNTIME") or
                          Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI-models/pixai/runtime.json")
            if config.exists():
                try:
                    runtime = json.loads(config.read_text(encoding="utf-8-sig"))
                    binary, packages = Path(runtime["base_executable"]), Path(runtime["purelib"])
                    if not binary.is_absolute() or not binary.is_file() or not packages.is_absolute() or not packages.is_dir():
                        raise ValueError("runtime paths")
                    executable, site = str(binary), str(packages)
                except (KeyError, ValueError, OSError) as exc:
                    raise PVIError("PREDICTOR_UNAVAILABLE","已登记的 PixAI 运行环境不可用。",503) from exc
        return [
            executable,
            "-I",
            "-c",
            f"import sys; sys.path[:0] = {[str(ROOT), site]!r}; from services.worker.model_entry import main; main()",
        ]

    def start(self, request, stdout=None):
        options = self.options
        # Ignore external Python overlays and ensure the host's WD runtime paths do not leak to PixAI.
        paths = {os.path.normcase(options[k]) for k in ("wd_cuda_bin", "wd_cudnn_bin")}
        env = os.environ.copy()
        baseline = [
            p
            for p in env.get("PATH", "").split(os.pathsep)
            if p and os.path.normcase(os.path.abspath(p.strip('"'))) not in paths
        ]
        adapter = request["manifest"]["adapter_id"] if request["action"] == "plan" else request["adapter_id"]
        overlay = (
            [options["wd_cuda_bin"], options["wd_cudnn_bin"]]
            if (adapter == "onnx-tagger-v1" and request["wd_overlay"])
            else []
        )
        env["PATH"] = os.pathsep.join([*overlay, *baseline])
        if options["gpu_budget"] is not None:
            env["CUDA_VISIBLE_DEVICES"] = options["gpu_budget"]["uuid"]
        process = subprocess.Popen(
            self.command(adapter),
            stdin=subprocess.PIPE,
            stdout=stdout,
            stderr=sys.stderr,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            owner = WindowsOwner(process)
        except BaseException:
            process.kill()
            process.wait()
            process.stdin.close()
            raise
        body = json.dumps(request | {"isolation": options}, separators=(",", ":")).encode() + b"\n"
        return process, owner, body

    @contextmanager
    def admitted_probe(self):
        if not self.plan_lock.acquire(timeout=0.25):
            raise PVIError("MODEL_CHECK_BUSY", "Isolated device check is busy; retry", 503)
        try:
            yield
        finally:
            self.plan_lock.release()

    def plan(self, manifest, *, stopping=None):
        from pvi_core.vision.tagging import content_identity

        policy = self.settings.model_device_policy
        key = checksum(content_identity(manifest))
        # Bound a single native admission check, coalesce overlapping previews, and bound the cache.
        with self.admitted_probe():
            self.guard_plan_stop(stopping)
            cached = self.cache.get(key)
            if cached is not None and monotonic() - cached[0] < 15:
                return cached[1]
            try:
                process, owner, body = self.start(
                    {
                        "action": "plan",
                        "manifest": manifest,
                        "policy": policy,
                        "wd_allow_mixed_cuda": self.settings.wd_allow_mixed_cuda,
                        "wd_overlay": policy != "FIXED" and self.settings.wd_allow_mixed_cuda,
                    },
                    subprocess.PIPE,
                )
                try:
                    output = self.read_plan(process, body, stopping)
                    if process.returncode:
                        raise OSError(f"isolated planner exited with {process.returncode}")
                    response = json.loads(output.splitlines()[-1])
                    if not isinstance(response, dict):
                        raise ValueError("isolated planner returned an invalid response")
                    if "error" in response:
                        error = response["error"]
                        raise PVIError(error["code"], error["message"], error["status"], **error["details"])
                    decision = response["decision"]
                    if not isinstance(decision, dict):
                        raise ValueError("isolated planner returned an invalid decision")
                finally:
                    owner.close()
                    process.wait()
                    if process.stdout:
                        process.stdout.close()
            except subprocess.TimeoutExpired as exc:
                raise PVIError("MODEL_PROCESS_UNAVAILABLE", "模型环境检查超时，请重试。", 503,
                               reason_code="MODEL_CHECK_TIMEOUT") from exc
            except (OSError, ValueError, IndexError, KeyError, TypeError) as exc:
                raise PVIError("MODEL_PROCESS_UNAVAILABLE", "无法启动或读取模型环境检查，请检查本机模型安装。", 503,
                               reason_code="MODEL_CHECK_FAILED") from exc
            if len(self.cache) >= 32:
                self.cache.clear()
            self.cache[key] = (monotonic(), decision)
            return decision

    @staticmethod
    def guard_plan_stop(stopping):
        if stopping is not None and stopping.is_set():
            raise PVIError("TASK_CANCELLED", "后台正在停止，已中止模型环境检查。", 409)

    @staticmethod
    def read_plan(process, body, stopping):
        if stopping is None:
            return process.communicate(body, timeout=12)[0]
        # Background jobs may encounter cold GPU/Python startup. Keep one
        # bounded probe and let worker shutdown interrupt the wait.
        deadline = monotonic() + 45
        while True:
            ModelProcesses.guard_plan_stop(stopping)
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, 45)
            try:
                return process.communicate(body, timeout=min(1, remaining))[0]
            except subprocess.TimeoutExpired:
                # communicate() already owns the input after its first call.
                body = None

    def run(self, manifest, job, stopping, *, wd_overlay=False):
        stop_path = self.settings.data_dir / "runtime" / f"model-stop-{uuid4().hex}.request"
        try:
            process, owner, body = self.start(
                {
                    "action": "predict",
                    "adapter_id": manifest["adapter_id"],
                    "wd_overlay": wd_overlay,
                    "stop_path": str(stop_path),
                    "settings": self.settings.model_dump(mode="json"),
                    "job": {
                        key: job[key] for key in ("job_id", "kind", "lease_token", "payload", "checkpoint")
                    },
                }
            )
            try:
                # The child cannot import a native runtime until Windows owns its lifetime.
                process.stdin.write(body)
                process.stdin.close()
                while process.poll() is None and not stopping.wait(0.1):
                    pass
                if process.poll() is None:
                    stop_path.touch(exist_ok=False)
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        return False
                if process.returncode:
                    raise OSError(f"isolated prediction exited with {process.returncode}")
                return True
            finally:
                owner.close()
                process.wait()
                process.stdin.close()
                stop_path.unlink(missing_ok=True)
        except OSError as exc:
            raise PVIError("MODEL_PROCESS_EXITED", "Isolated prediction process exited", 503) from exc
