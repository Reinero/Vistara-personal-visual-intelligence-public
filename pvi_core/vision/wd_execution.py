"""Opt-in ONNX Runtime recipes for the registered WD model."""

from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError

CPU = "CPUExecutionProvider"
CUDA = "CUDAExecutionProvider"
CUDA_OPTIONS = {"device_id": 0, "use_tf32": 0, "cudnn_conv_algo_search": "HEURISTIC"}
QUALIFIED_FINGERPRINT = "63f786e3b970d321dcb8e0a26f46c5eaa883aeb755a99954efcfbd7774f274f8"
QUALIFIED_ORT_VERSION = "1.31.0"


def qualified_wd(manifest):
    from pvi_core.vision.tagging import content_identity

    return checksum(content_identity(manifest)) == QUALIFIED_FINGERPRINT


def input_runtime_versions(manifest):
    """Keep the registered model identity, but key new WD inputs by the actual decoder."""
    pinned = manifest["runtime_versions"]
    if (manifest.get("adapter_id") == "onnx-tagger-v1" and pinned.get("Pillow") == "12.3.0"
            and version("Pillow") == "13.0.0" and qualified_wd(manifest)):
        return pinned | {"Pillow": "13.0.0"}
    return pinned


def ort_distribution(ort):
    loaded = Path(ort.__file__).resolve()
    owners = []
    for name in ("onnxruntime", "onnxruntime-gpu"):
        try:
            package = distribution(name)
        except PackageNotFoundError:
            continue
        if Path(package.locate_file("onnxruntime/__init__.py")).resolve() == loaded:
            owners.append((name, package.version))
    require(len(owners) == 1 and owners[0][1] == ort.__version__, "MODEL_RUNTIME_MISMATCH")
    return owners[0][0]


def runtime_version(name):
    try:
        return version(name)
    except PackageNotFoundError:
        if name != "onnxruntime":
            raise
        return version("onnxruntime-gpu")


def build_wd_recipe(manifest, fingerprint, placement, ort):
    require(fingerprint == QUALIFIED_FINGERPRINT, "MODEL_EXECUTION_RECIPE_INVALID")
    require(placement in {"CPU_ONLY", "GPU_ONLY", "MIXED"}, "MODEL_EXECUTION_RECIPE_INVALID")
    provider = ort_distribution(ort)
    require(
        ort.__version__ == QUALIFIED_ORT_VERSION == manifest["runtime_versions"]["onnxruntime"],
        "MODEL_RUNTIME_MISMATCH",
    )
    gpu = placement != "CPU_ONLY"
    require(not gpu or provider == "onnxruntime-gpu", "MODEL_GPU_UNAVAILABLE", status=503)
    parameters = {"threads": 4, "ort_distribution": provider, "ort_build": checksum(ort.get_build_info())}
    if gpu:
        parameters.update(CUDA_OPTIONS)
    return {
        "version": 1,
        "fingerprint": fingerprint,
        "device": "cuda:0" if gpu else "cpu",
        "provider": "onnxruntime",
        "dtype": "float32",
        "placement": placement,
        "runtime_versions": input_runtime_versions(manifest),
        "adapter_revision": "onnx-tagger-v1/device-recipe-v1",
        "runtime_parameters": parameters,
    }


def plan_wd_execution(policy, manifest):
    from pvi_core.vision.tagging import content_identity

    try:
        import onnxruntime as ort
    except ImportError as exc:
        raise PVIError("PREDICTOR_UNAVAILABLE", "ONNX Runtime unavailable", 503) from exc

    fingerprint = checksum(content_identity(manifest))
    cpu = build_wd_recipe(manifest, fingerprint, "CPU_ONLY", ort)
    candidate = None
    if policy != "CPU_ONLY":
        candidate = cpu["runtime_parameters"]["ort_distribution"] == "onnxruntime-gpu" and (
            CUDA in ort.get_available_providers()
        )
    selected = "gpu" if candidate else "cpu"
    reason = "MODEL_GPU_UNAVAILABLE" if policy == "AUTO" and not candidate else None
    decision = {
        "policy": policy,
        "registered_device": "cpu",
        "selected_device": selected,
        "gpu_candidate": candidate,
        "admitted": True,
        "reason_code": reason,
    }
    if policy == "GPU_ONLY" and not candidate:
        rejected = decision | {
            "admitted": False,
            "selected_device": None,
            "reason_code": "MODEL_GPU_UNAVAILABLE",
        }
        raise PVIError("MODEL_GPU_UNAVAILABLE", "WD GPU_ONLY requires CUDA", 503, device_plan=rejected)
    if policy == "CPU_ONLY":
        return decision | {"recipes": {"cpu": cpu}}
    # A CPU installation cannot freeze a CUDA descriptor for its ORT distribution.
    if policy == "AUTO" and cpu["runtime_parameters"]["ort_distribution"] == "onnxruntime":
        return decision
    gpu = build_wd_recipe(manifest, fingerprint, "MIXED" if policy == "AUTO" else "GPU_ONLY", ort)
    return decision | {"recipes": {"gpu": gpu, "cpu": cpu} if policy == "AUTO" else {"gpu": gpu}}
