"""Resolve a start-up device without giving a different recipe an existing identity."""

from collections.abc import Callable
from typing import Literal

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError

DevicePolicy = Literal["FIXED", "AUTO", "GPU_ONLY", "CPU_ONLY"]


def registered_device(manifest: dict) -> str:
    return "gpu" if manifest.get("device") == "cuda:0" else "cpu"


def gpu_available(manifest: dict) -> bool:
    try:
        if manifest["adapter_id"] == "onnx-tagger-v1":
            import onnxruntime

            return "CUDAExecutionProvider" in onnxruntime.get_available_providers()
        import torch
    except ImportError:
        return False
    if not torch.cuda.is_available():
        return False
    if registered_device(manifest) == "gpu":
        if list(torch.cuda.get_device_capability(0)) != manifest["cuda_capability"]:
            raise PVIError(
                "MODEL_RUNTIME_MISMATCH", "CUDA capability differs from the registered recipe", 503
            )
        if manifest["dtype"] == "bfloat16" and not torch.cuda.is_bf16_supported():
            return False
    return True


def resolve_device(
    policy: DevicePolicy,
    manifest: dict,
    probe_gpu: Callable[[dict], bool] = gpu_available,
) -> dict:
    fixed = registered_device(manifest)
    reason = None
    candidate = None
    if policy == "FIXED":
        selected = fixed
    elif policy == "CPU_ONLY":
        selected = "cpu"
    elif policy in {"AUTO", "GPU_ONLY"}:
        candidate = probe_gpu(manifest)
        if candidate and (fixed == "gpu" or policy == "GPU_ONLY"):
            selected = "gpu"
        elif policy == "AUTO":
            selected = "cpu"
            reason = (
                "GPU_RECIPE_NOT_REGISTERED_USING_CPU" if candidate else "GPU_UNAVAILABLE_USING_REGISTERED_CPU"
            )
        else:
            selected = None
            reason = "MODEL_GPU_UNAVAILABLE"
    else:
        raise ValueError(f"Unknown model device policy: {policy}")
    admitted = selected == fixed
    if selected is not None and not admitted:
        reason = "MODEL_EXECUTION_RECIPE_REQUIRED"
    return {
        "policy": policy,
        "registered_device": fixed,
        "selected_device": selected,
        "gpu_candidate": candidate,
        "admitted": admitted,
        "reason_code": reason,
    }


def check_device(policy: DevicePolicy, manifest: dict) -> dict:
    decision = resolve_device(policy, manifest, gpu_available)
    if not decision["admitted"]:
        raise PVIError(
            decision["reason_code"],
            "No registered execution recipe matches the device policy",
            503,
            device_plan=decision,
        )
    return decision


def plan_execution(policy: DevicePolicy, manifest: dict, *, wd_allow_mixed_cuda: bool = False) -> dict:
    if policy != "FIXED" and manifest["adapter_id"] == "onnx-tagger-v1" and wd_allow_mixed_cuda:
        from pvi_core.vision.wd_execution import plan_wd_execution, qualified_wd

        if qualified_wd(manifest):
            return plan_wd_execution(policy, manifest)
    # WD and already fixed CPU models retain the admitted registered recipe.
    if policy == "FIXED" or manifest["adapter_id"] != "pixai-local-v1" or manifest["device"] != "cuda:0":
        return check_device(policy, manifest)
    decision = resolve_device(policy, manifest, gpu_available)
    selected = decision["selected_device"]
    if selected is None:
        raise PVIError(
            "MODEL_GPU_UNAVAILABLE", "GPU_ONLY requires an available GPU", 503, device_plan=decision
        )
    from pvi_core.vision.tagging import content_identity

    fingerprint = checksum(content_identity(manifest))
    return decision | {
        "admitted": True,
        "reason_code": "MODEL_GPU_UNAVAILABLE" if policy == "AUTO" and selected == "cpu" else None,
        "recipes": {
            device: build_pixai_recipe(manifest, fingerprint, device)
            for device in (("gpu", "cpu") if policy == "AUTO" else (selected,))
        },
    }


def build_pixai_recipe(manifest: dict, fingerprint: str, device: str, *, capability=None) -> dict:
    gpu = device == "gpu"
    params = {"threads": 4}
    if gpu:
        params["compute_capability"] = capability or ".".join(map(str, manifest["cuda_capability"]))
    return {
        "version": 1,
        "fingerprint": fingerprint,
        "device": "cuda:0" if gpu else "cpu",
        "provider": "torch",
        "dtype": manifest["dtype"] if gpu else "float32",
        "placement": "GPU_ONLY" if gpu else "CPU_ONLY",
        "runtime_versions": manifest["runtime_versions"],
        "adapter_revision": manifest["implementation"],
        "runtime_parameters": params,
    }
