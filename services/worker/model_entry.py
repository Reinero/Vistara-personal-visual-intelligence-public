"""Private, Windows-owned model process for a single admission check or job."""

import json
import sys
import threading
from contextlib import redirect_stdout
from pathlib import Path

from pvi_core.kernel.types import PVIError


def runtime(adapter, config, wd_overlay):
    if adapter not in {"onnx-tagger-v1", "pixai-local-v1"}:
        raise ValueError("unsupported isolated model adapter")
    if adapter == "onnx-tagger-v1" and wd_overlay:
        sys.path.insert(0, config["wd_ort_root"])


def plan(request):
    from importlib.util import find_spec

    from pvi_core.vision.device_policy import plan_execution

    try:
        packages = (
            ("torch", "torchvision", "timm", "transformers", "safetensors")
            if request["manifest"]["adapter_id"] == "pixai-local-v1"
            else ("onnxruntime",)
        )
        if not all(find_spec(package) is not None for package in packages):
            raise PVIError("PREDICTOR_UNAVAILABLE", "Isolated runtime dependencies unavailable", 503,
                           reason_code="MODEL_DEPENDENCY_MISSING")
        with redirect_stdout(sys.stderr):
            if "managed_capability" in request:
                from pvi_core.vision.pixai_devices import managed_plan
                decision = managed_plan(request["policy"], request["manifest"], request["managed_capability"])
            else:
                decision = plan_execution(
                    request["policy"], request["manifest"], wd_allow_mixed_cuda=request["wd_allow_mixed_cuda"]
                )
        return {"decision": decision}
    except PVIError as error:
        return {
            "error": {
                "code": error.code,
                "message": str(error),
                "status": error.status,
                "details": error.details,
            }
        }


def run(request):
    from filelock import FileLock

    from pvi_core.bootstrap.container import build
    from pvi_core.platform.config import GpuBudgetConfig, Settings
    from pvi_core.vision.gpu_budget import GpuBudget

    config = request["settings"]
    gpu_budget = config.pop("model_processes").get("gpu_budget")
    settings = Settings.model_validate(config)
    stopping = threading.Event()
    request_stop = Path(request["stop_path"])

    def monitor_stop():
        while not stopping.wait(0.1):
            if request_stop.exists():
                stopping.set()

    threading.Thread(target=monitor_stop, daemon=True).start()
    # The parent worker dispatches serially. The OS lock also fences off an old
    # native process during worker/epoch turnover until it actually exits.
    with FileLock(str(settings.data_dir / "runtime" / "model-gpu.lock"), timeout=10):
        container = build(settings, isolated_model_child=True)
        try:
            if gpu_budget is not None:
                container.tagging.live_gpu_budget = GpuBudget(GpuBudgetConfig.model_validate(gpu_budget))
            container.tagging.run(request["job"], stopping)
        finally:
            container.store.engine.dispose()


def main():
    request = json.loads(sys.stdin.buffer.readline())
    action = request["action"]
    adapter = request["manifest"]["adapter_id"] if action == "plan" else request["adapter_id"]
    runtime(adapter, request["isolation"], request["wd_overlay"])
    if action == "plan":
        print(json.dumps(plan(request)), flush=True)
    elif action == "predict":
        run(request)
    else:
        raise ValueError("unsupported private model process action")
