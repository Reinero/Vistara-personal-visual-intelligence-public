"""Host-side launcher: no ONNX Runtime or Torch imports in the service process."""

import hashlib
import json
import os
import re
import subprocess
import sys
import sysconfig
import threading
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from uuid import uuid4

from pvi_core.kernel import pixai_compat
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.process_owner import WindowsOwner
from pvi_core.vision.pixai_devices import selected_device, effective_policy, LOAD_MIB, INFER_MIB, DESKTOP_MIB

ROOT = Path(__file__).resolve().parents[2]


def managed_pixai():
    try:
        directory = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI-models/pixai/pillow13-cu128"
        record = json.loads((directory / "ready.json").read_text(encoding="utf-8"))
        lock = ROOT / "configs/pixai-windows.lock"
        if record.get("lock_sha256") != hashlib.sha256(lock.read_bytes()).hexdigest():
            return None
        manifest = directory / "manifest.json"
        site = directory / "runtime/Lib/site-packages"
        if manifest.is_file() and site.is_dir() and re.fullmatch(r"[0-9a-f]{64}", str(record["fingerprint"])):
            return manifest, site, record["fingerprint"]
    except (KeyError, OSError, ValueError, TypeError):
        pass
    return None


def transient_model_error(error):
    return error.code in {"MODEL_CHECK_BUSY", "MODEL_GPU_PRESSURE"} or error.details.get("reason_code") in {
        "MODEL_CHECK_TIMEOUT", "MODEL_START_TRANSIENT", "MODEL_CHILD_EXITED",
    }


def start_reason(error):
    # A missing interpreter, broken command or access denial requires repair.
    if getattr(error, "winerror", None) in {8, 32, 33, 1450, 1455} or error.errno in {11, 12, 16, 26}:
        return "MODEL_START_TRANSIENT"
    return "MODEL_START_FAILED"


class ModelProcesses:
    def __init__(self, settings, *, store=None, taggers=None):
        self.store = store
        self.taggers = taggers
        self.settings = settings
        self.options = settings.model_processes.model_dump()
        self.cache = {}
        self.plan_lock = threading.Lock()

    def uses_managed_pixai(self, manifest):
        from pvi_core.vision.tagging import content_identity

        if manifest["adapter_id"] != "pixai-local-v1":
            return False
        managed = managed_pixai()
        return managed is not None and managed[2] == checksum(content_identity(manifest))

    def upgraded_manifest(self, manifest):
        from pvi_core.vision.tagging import content_identity

        if (self.store is None or manifest["adapter_id"] != "pixai-local-v1"
                or checksum(content_identity(manifest)) != pixai_compat.SOURCE):
            return None
        with self.store.read() as tx:
            selected = tx.connection.exec_driver_sql(
                "SELECT value FROM app_state WHERE name=?", (pixai_compat.KEY,)
            ).scalar()
            if selected is None:
                return None
            require(selected == pixai_compat.RUNTIME, "MODEL_RUNTIME_MISMATCH")
            runtime = self.taggers.manifest(tx, selected)
            require(self.uses_managed_pixai(runtime), "MODEL_RUNTIME_MISMATCH")
            return runtime

    def applies(self, manifest):
        return (self.options["enabled"] or self.uses_managed_pixai(manifest)
                or self.upgraded_manifest(manifest) is not None)

    def command(self, adapter=None, *, managed=False):
        # Launch the actual interpreter, avoiding the Windows venv redirector
        # spawning a grandchild before the redirector can be assigned to our job.
        site = sysconfig.get_path("purelib")
        executable = sys._base_executable
        extra = []
        if managed:
            runtime = managed_pixai()
            if not runtime:
                raise PVIError("PREDICTOR_UNAVAILABLE", "托管 PixAI 环境不可用，请重新安装。", 503)
            extra = [site]
            site = str(runtime[1])
        elif adapter == "pixai-local-v1":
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
                    raise PVIError("PREDICTOR_UNAVAILABLE", "已登记的 PixAI 运行环境不可用。", 503,
                                   reason_code="MODEL_RUNTIME_CONFIG_INVALID") from exc
        return [
            executable,
            "-I",
            "-c",
            f"import sys; sys.path[:0] = {[str(ROOT), site, *extra]!r}; from services.worker.model_entry import main; main()",
        ]

    def start(self, request, stdout=None):
        options = self.options
        # Ignore external Python overlays and ensure the host's WD runtime paths do not leak to PixAI.
        paths = {os.path.normcase(options[k]) for k in ("wd_cuda_bin", "wd_cudnn_bin") if options[k]}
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
        managed = request.pop("managed_pixai", False)
        if managed:
            selected = selected_device()
            env["CUDA_VISIBLE_DEVICES"] = selected.get("uuid", "-1")
            if request["action"] == "plan":
                request["managed_capability"] = selected.get("capability")
            elif selected.get("total"):
                settings = request["settings"]["model_processes"]
                budget = settings.get("gpu_budget")
                if budget and budget["uuid"] != selected["uuid"]:
                    raise PVIError("MODEL_GPU_UNAVAILABLE", "显卡与图库资源预算绑定不一致", 503)
                if not budget:
                    settings["gpu_budget"] = dict(
                        uuid=selected["uuid"], hard_used_mib=selected["total"] - DESKTOP_MIB,
                        load_reserve_mib=LOAD_MIB, inference_reserve_mib=INFER_MIB,
                    )
        elif options["gpu_budget"] is not None:
            env["CUDA_VISIBLE_DEVICES"] = options["gpu_budget"]["uuid"]
        process = subprocess.Popen(
            self.command(adapter, managed=True) if managed else self.command(adapter),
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

        upgraded = self.upgraded_manifest(manifest)
        if upgraded:
            decision = self.plan(upgraded, stopping=stopping)
            recipes = {d: pixai_compat.compatible_recipe(r, device_verified=True)
                       for d, r in decision["recipes"].items()}
            return decision | {"recipes": recipes}
        managed = self.uses_managed_pixai(manifest)
        policy = self.settings.model_device_policy
        key = checksum(content_identity(manifest))
        if managed:
            device = selected_device()
            policy = effective_policy(policy, device)
            key = checksum([key, device, policy])
        # Bound a single native admission check, coalesce overlapping previews, and bound the cache.
        with self.admitted_probe():
            self.guard_plan_stop(stopping)
            cached = self.cache.get(key)
            if cached is not None and monotonic() - cached[0] < 15:
                return cached[1]
            reason = "MODEL_CHECK_PROTOCOL"
            try:
                reason = "MODEL_START_FAILED"
                process, owner, body = self.start(
                    {
                        "action": "plan",
                        "managed_pixai": managed,
                        "manifest": manifest,
                        "policy": policy,
                        "wd_allow_mixed_cuda": self.settings.wd_allow_mixed_cuda,
                        "wd_overlay": policy != "FIXED" and self.settings.wd_allow_mixed_cuda,
                    },
                    subprocess.PIPE,
                )
                reason = "MODEL_CHECK_PROTOCOL"
                try:
                    output = self.read_plan(process, body, stopping)
                    if process.returncode:
                        reason = "MODEL_CHILD_EXITED"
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
                if reason == "MODEL_START_FAILED" and isinstance(exc, OSError):
                    reason = start_reason(exc)
                raise PVIError("MODEL_PROCESS_UNAVAILABLE", "无法启动或读取模型环境检查，请检查本机模型安装。", 503,
                               reason_code=reason) from exc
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
        started = False
        try:
            process, owner, body = self.start(
                {
                    "action": "predict",
                    "managed_pixai": self.uses_managed_pixai(manifest),
                    "adapter_id": manifest["adapter_id"],
                    "wd_overlay": wd_overlay,
                    "stop_path": str(stop_path),
                    "settings": self.settings.model_dump(mode="json"),
                    "job": {
                        key: job[key] for key in ("job_id", "kind", "lease_token", "payload", "checkpoint")
                    } | {"parallel_people": job.get("parallel_people", False), "resume_on_stop": job.get("resume_on_stop", False)},
                }
            )
            started = True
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
            raise PVIError("MODEL_PROCESS_EXITED", "Isolated prediction process exited", 503,
                           reason_code="MODEL_CHILD_EXITED" if started else start_reason(exc)) from exc
