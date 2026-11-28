import sys

import pytest

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import GpuBudgetConfig, ModelProcessesConfig, Settings, load_settings
from pvi_core.vision.gpu_budget import GpuBudget
from services.desktop.runtime_controller import write_profile


def test_gpu_budget_stops_before_load_and_after_external_spike():
    config = GpuBudgetConfig(
        uuid="GPU-00000000-0000-0000-0000-000000000001",
        load_reserve_mib=2048,
        inference_reserve_mib=512,
    )
    samples = iter([(10_240, 6_144), (3_072, 13_312), (12_000, 4_384)])

    def probe(uuid):
        assert uuid == config.uuid
        return next(samples)

    budget = GpuBudget(config, probe)
    with pytest.raises(PVIError, match="余量不足") as load:
        budget.check(loading=True)
    assert load.value.code == "MODEL_GPU_PRESSURE"
    budget.check(loading=True)
    budget.check(loading=False)
    stamp, used, free = budget.last_sample
    budget.last_sample = (stamp - 2, used, free)
    with pytest.raises(PVIError, match="余量不足"):
        budget.check(loading=False)


@pytest.mark.skipif(sys.platform != "win32", reason="Managed model processes are Windows-only")
def test_managed_profile_preserves_optional_gpu_budget(tmp_path):
    options = ModelProcessesConfig(
        enabled=True,
        wd_ort_root=str(tmp_path),
        wd_cuda_bin=str(tmp_path),
        wd_cudnn_bin=str(tmp_path),
        gpu_budget=GpuBudgetConfig(
            uuid="GPU-00000000-0000-0000-0000-000000000001",
            load_reserve_mib=2048,
            inference_reserve_mib=512,
        ),
    )
    settings = Settings(data_dir=tmp_path / "data", model_processes=options)
    path = write_profile(settings, tmp_path / "profile.toml")
    assert load_settings(path).model_processes == options
