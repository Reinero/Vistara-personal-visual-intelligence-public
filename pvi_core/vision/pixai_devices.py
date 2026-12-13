"""Managed PixAI device self-test and execution policy. No Torch import in the host."""

import csv
import json
import os
import shutil
import subprocess
from pathlib import Path

from pvi_core.kernel.types import PVIError

MIB = 1024 ** 2
# Concurrent headroom, not the manufacturer's memory rating.
LOAD_MIB = 4096
INFER_MIB = 1024
DESKTOP_MIB = 768
MIN_DRIVER = (572, 61)


def query_devices():
    tool = shutil.which("nvidia-smi.exe")
    if not tool:
        return []
    try:
        output = subprocess.check_output(
            [tool, "--query-gpu=uuid,name,compute_cap,memory.total,memory.free,driver_version",
             "--format=csv,noheader,nounits"], text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        devices = []
        for row in csv.reader(output.splitlines(), skipinitialspace=True):
            if len(row) != 6:
                continue
            uuid, name, cap, total, free, driver = row
            if not uuid.startswith("GPU-") or not total.isdecimal() or not free.isdecimal():
                continue
            devices.append(dict(uuid=uuid, name=name, capability=cap, total=int(total),
                                free=int(free), driver=driver))
        return devices
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def rejection(device):
    try:
        if tuple(map(int, device["driver"].split("."))) < MIN_DRIVER:
            return "驱动版本过低，需 572.61 或更新版本"
        if int(device["capability"].split(".")[0]) < 8:
            return "需要支持原生 BF16 的 NVIDIA GPU"
    except ValueError:
        return "无法确认驱动或计算能力"
    if device["total"] < LOAD_MIB + DESKTOP_MIB:
        return "总显存不足"
    if device["free"] < LOAD_MIB + DESKTOP_MIB:
        return "当前空闲显存不足，请关闭占用显存的程序后重试"
    return None


def check_cuda(torch, capability):
    if not torch.cuda.is_available():
        raise PVIError("MODEL_GPU_UNAVAILABLE", "无法使用 CUDA", 503)
    major, minor = torch.cuda.get_device_capability(0)
    binary = any(f"sm_{major}{i}" in torch.cuda.get_arch_list() for i in range(minor + 1))
    if (not binary or f"{major}.{minor}" != capability
            or not torch.cuda.is_bf16_supported(including_emulation=False)):
        raise PVIError("MODEL_GPU_UNAVAILABLE", "当前 CUDA 运行包或 BF16 算子与设备不兼容", 503)
    free, _ = torch.cuda.mem_get_info(0)
    if free < (LOAD_MIB + DESKTOP_MIB) * MIB:
        raise PVIError("MODEL_GPU_PRESSURE", "可用显存低于加载和桌面保留预算", 503)


def selected_device():
    folder = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI-models/pixai/pillow13-cu128"
    try:
        record = json.loads((folder / "ready.json").read_text(encoding="utf8"))
        # v0.3.0 installations passed a real GPU smoke test on CUDA device 0.
        if "device" not in record:
            return dict(policy="GPU_ONLY", uuid="0", capability="12.0")
        device = record["device"]
        from pvi_core.kernel.pixai_compat import BRIDGED
        if (device["policy"] in ("GPU_ONLY", "AUTO") and device["uuid"].startswith("GPU-")
                and device["capability"] and device["capability"] in BRIDGED.values()
                and isinstance(device["total"], int) and device["total"] >= LOAD_MIB + DESKTOP_MIB):
            return device
        if device["policy"] == "CPU_ONLY":
            return dict(policy="CPU_ONLY")
    except (ValueError, KeyError, OSError, TypeError, AttributeError):
        pass
    raise PVIError("MODEL_RUNTIME_MISMATCH", "请重新运行 PixAI 设备自检", 503)


def effective_policy(policy, device):
    mode = device["policy"]
    if policy in {"CPU_ONLY", "GPU_ONLY"}:
        if mode not in {"AUTO", policy}:
            raise PVIError("MODEL_GPU_UNAVAILABLE", "当前图库设备策略与已验证设备不一致，请重新自检。", 503)
        return policy
    return mode


def managed_plan(policy, manifest, capability):
    from pvi_core.kernel.pixai_compat import RUNTIME
    from pvi_core.kernel.tag_types import checksum, require
    from pvi_core.vision.device_policy import build_pixai_recipe, resolve_device
    from pvi_core.vision.tagging import content_identity

    require(checksum(content_identity(manifest)) == RUNTIME, "MODEL_RUNTIME_MISMATCH")

    def probe(_):
        import torch
        try:
            check_cuda(torch, capability)
            return True
        except (PVIError, RuntimeError) as exc:
            if policy == "GPU_ONLY":
                if isinstance(exc, PVIError):
                    raise
                raise PVIError("MODEL_GPU_UNAVAILABLE", "GPU 自检或显存准入失败", 503) from exc
            return False

    decision = resolve_device(policy, manifest, probe)
    selected = decision["selected_device"]
    require(selected, "MODEL_GPU_UNAVAILABLE")
    devices = ("gpu", "cpu") if policy == "AUTO" else (selected,)
    recipes = {device: build_pixai_recipe(manifest, RUNTIME, device, capability=capability)
               for device in devices}
    return decision | {"admitted": True, "recipes": recipes,
                       "reason_code": "MODEL_GPU_UNAVAILABLE" if policy == "AUTO" and selected == "cpu" else None}
