import hashlib
import sys
from types import SimpleNamespace

import pytest

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings, load_settings
from pvi_core.vision.adapters.onnx_tagger import OnnxTagger
from pvi_core.vision.device_policy import resolve_device
from services.desktop.runtime_controller import write_profile


@pytest.mark.parametrize(
    "policy,device,candidate,selected,admitted",
    [
        ("AUTO", "cpu", False, "cpu", True),
        ("AUTO", "cpu", True, "cpu", True),
        ("AUTO", "cuda:0", True, "gpu", True),
        ("AUTO", "cuda:0", False, "cpu", False),
        ("GPU_ONLY", "cuda:0", True, "gpu", True),
        ("GPU_ONLY", "cpu", True, "gpu", False),
        ("GPU_ONLY", "cuda:0", False, None, False),
    ],
)
def test_device_policy_requires_matching_registered_recipe(policy, device, candidate, selected, admitted):
    manifest = {"device": device}
    plan = resolve_device(policy, manifest, lambda _: candidate)
    assert plan["admitted"] is admitted and plan["selected_device"] == selected
    if candidate and device == "cpu" and policy == "AUTO":
        assert plan["reason_code"] == "GPU_RECIPE_NOT_REGISTERED_USING_CPU"


def test_fixed_and_cpu_only_never_probe_cuda_and_config_roundtrips(tmp_path):
    def unexpected(_):
        pytest.fail("CUDA must not be probed")

    manifest = {"device": "cuda:0"}
    assert resolve_device("FIXED", manifest, unexpected)["admitted"]
    assert not resolve_device("CPU_ONLY", manifest, unexpected)["admitted"]
    assert resolve_device("CPU_ONLY", {"device": "cpu"}, unexpected)["admitted"]
    legacy = tmp_path / "old.toml"
    settings = Settings(data_dir=tmp_path / "data")
    legacy.write_text(f'data_dir = "{settings.data_dir.as_posix()}"', encoding="utf-8")
    assert load_settings(legacy).model_device_policy == "FIXED"
    configured = write_profile(
        settings.model_copy(update={"model_device_policy": "CPU_ONLY"}), tmp_path / "new.toml"
    )
    assert load_settings(configured).model_device_policy == "CPU_ONLY"


@pytest.mark.parametrize(
    "providers,reject",
    [(["CUDAExecutionProvider", "CPUExecutionProvider"], False), (["CPUExecutionProvider"], True)],
)
def test_strict_onnx_cuda_blocks_provider_fallback(tmp_path, monkeypatch, providers, reject):
    weights = b"probe"
    path = tmp_path / "model.onnx"
    path.write_bytes(weights)
    manifest = {
        "weights": {"path": str(path), "sha256": hashlib.sha256(weights).hexdigest()},
        "runtime_versions": {},
    }
    entries = {}
    options = SimpleNamespace(add_session_config_entry=entries.__setitem__)
    calls = []

    def constructor(_weights, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            get_providers=lambda: providers,
            disable_fallback=lambda: calls.append("disabled"),
            get_inputs=lambda: [SimpleNamespace(name="pixels", type="tensor(float)")],
            get_outputs=lambda: [{}],
        )

    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        SimpleNamespace(
            SessionOptions=lambda: options,
            InferenceSession=constructor,
            get_available_providers=lambda: ["CUDAExecutionProvider"],
        ),
    )
    if reject:
        with pytest.raises(PVIError, match="自动标签") as error:
            OnnxTagger(manifest, strict_cuda=True)
        assert error.value.code == "MODEL_GPU_UNAVAILABLE"
    else:
        assert OnnxTagger(manifest, strict_cuda=True).input == "pixels"
    assert entries == {"session.disable_cpu_ep_fallback": "1"}
    assert calls[0]["providers"] == [("CUDAExecutionProvider", {"device_id": 0})]
    assert calls[0]["enable_fallback"] is False and calls[1] == "disabled"
