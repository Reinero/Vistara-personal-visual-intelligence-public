"""Live admission for the GPU assigned to an isolated model process."""

import logging
import subprocess
import time

from pvi_core.kernel.types import PVIError

logger = logging.getLogger(__name__)


def device_memory(uuid):
    response = subprocess.check_output(
        [
            "nvidia-smi",
            "--id",
            uuid,
            "--query-gpu=uuid,memory.used,memory.free",
            "--format=csv,noheader,nounits",
        ],
        text=True,
        timeout=2,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    observed, used, free = (value.strip() for value in response.strip().split(","))
    if observed.lower() != uuid.lower():
        raise ValueError("NVIDIA device UUID differs")
    return int(used), int(free)


class GpuBudget:
    def __init__(self, config, probe=device_memory):
        self.config = config
        self.probe = probe
        self.last_sample = None

    def check(self, loading, *, refresh=False):
        config = self.config
        now = time.monotonic()
        try:
            if refresh or loading or not self.last_sample or now - self.last_sample[0] >= 2:
                used, free = self.probe(config.uuid)
                self.last_sample = (now, used, free)
                logger.info("GPU budget sample uuid=%s used_mib=%d free_mib=%d", config.uuid, used, free)
            _, used, free = self.last_sample
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise PVIError("MODEL_GPU_PRESSURE", "暂时无法核验目标显卡余量。", 503) from exc
        reserve = config.load_reserve_mib if loading else config.inference_reserve_mib
        if free < reserve or used + reserve >= config.hard_used_mib:
            raise PVIError(
                "MODEL_GPU_PRESSURE",
                "目标显卡余量不足，已保留已完成的预测。",
                503,
                gpu_uuid=config.uuid,
                used_mib=used,
                free_mib=free,
                reserve_mib=reserve,
            )
