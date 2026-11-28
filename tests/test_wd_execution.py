import sys
from types import SimpleNamespace

import pytest

from pvi_core.kernel.execution_recipes import validate_recipe
from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.vision import wd_execution as wd
from pvi_core.vision.adapters.onnx_tagger import translate_cuda_error
from pvi_core.vision.device_policy import plan_execution
from pvi_core.vision.tagging import content_identity


@pytest.fixture
def model(monkeypatch):
    fixture = {
        "adapter_id": "onnx-tagger-v1",
        "weights": {"sha256": "a" * 64},
        "labels": {"sha256": "b" * 64},
        "runtime_versions": {"onnxruntime": wd.QUALIFIED_ORT_VERSION},
    }
    monkeypatch.setattr(wd, "QUALIFIED_FINGERPRINT", checksum(content_identity(fixture)))
    return fixture


def engine(monkeypatch, package, probe):
    ort = SimpleNamespace(
        __version__=wd.QUALIFIED_ORT_VERSION,
        get_build_info=lambda: "ort-build",
        get_available_providers=probe,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setattr(wd, "ort_distribution", lambda _: package)
    return ort


def test_wd_gpu_mixed_strict_and_cpu_cannot_share_prediction_identity(monkeypatch, model):
    engine(monkeypatch, "onnxruntime-gpu", lambda: [wd.CUDA, wd.CPU])
    auto = plan_execution("AUTO", model, wd_allow_mixed_cuda=True)
    strict = plan_execution("GPU_ONLY", model, wd_allow_mixed_cuda=True)
    cpu = plan_execution("CPU_ONLY", model, wd_allow_mixed_cuda=True)
    assert auto["recipes"]["cpu"] == cpu["recipes"]["cpu"]
    recipes = [auto["recipes"]["gpu"], strict["recipes"]["gpu"], cpu["recipes"]["cpu"]]
    assert [r["placement"] for r in recipes] == ["MIXED", "GPU_ONLY", "CPU_ONLY"]
    assert len({validate_recipe(r, r["fingerprint"]) for r in recipes}) == 3
    assert recipes[0]["runtime_parameters"]["use_tf32"] == 0


def test_cpu_only_never_probes_cuda_and_auto_on_cpu_wheel_keeps_legacy(monkeypatch, model):
    engine(monkeypatch, "onnxruntime", lambda: pytest.fail("Unexpected CUDA check"))
    cpu = plan_execution("CPU_ONLY", model, wd_allow_mixed_cuda=True)
    auto = plan_execution("AUTO", model, wd_allow_mixed_cuda=True)
    assert "gpu" not in cpu["recipes"] and "recipes" not in auto
    assert auto["reason_code"] == "MODEL_GPU_UNAVAILABLE"
    with pytest.raises(PVIError) as error:
        plan_execution("GPU_ONLY", model, wd_allow_mixed_cuda=True)
    assert error.value.code == "MODEL_GPU_UNAVAILABLE"


def test_other_weights_and_unconfigured_policy_keep_legacy(monkeypatch, model):
    engine(monkeypatch, "onnxruntime-gpu", lambda: [wd.CUDA, wd.CPU])
    other = model | {"weights": {"sha256": "f" * 64}}
    assert "recipes" not in plan_execution("AUTO", other, wd_allow_mixed_cuda=True)
    assert "recipes" not in plan_execution("AUTO", model)
    assert "recipes" not in plan_execution("FIXED", model, wd_allow_mixed_cuda=True)


def test_ort_distribution_owner_fails_closed_for_colliding_wheels(monkeypatch, tmp_path):
    actual = tmp_path / "gpu" / "onnxruntime/__init__.py"
    ort = SimpleNamespace(__file__=str(actual), __version__=wd.QUALIFIED_ORT_VERSION)
    paths = {"onnxruntime-gpu": actual, "onnxruntime": tmp_path / "cpu" / actual.name}
    monkeypatch.setattr(
        wd,
        "distribution",
        lambda name: SimpleNamespace(version=wd.QUALIFIED_ORT_VERSION, locate_file=lambda _: paths[name]),
    )
    assert wd.ort_distribution(ort) == "onnxruntime-gpu"
    paths["onnxruntime"] = actual
    with pytest.raises(PVIError) as error:
        wd.ort_distribution(ort)
    assert error.value.code == "MODEL_RUNTIME_MISMATCH"


def test_only_cuda_provider_or_cuda_memory_errors_are_translated(monkeypatch):
    class EPFail(RuntimeError):
        pass

    monkeypatch.setitem(
        sys.modules, "onnxruntime.capi", SimpleNamespace(_pybind_state=SimpleNamespace(EPFail=EPFail))
    )
    for exc, code in (
        (EPFail("CUDA provider failed"), "MODEL_GPU_UNAVAILABLE"),
        (RuntimeError("CUDA failure 2: out of memory"), "PREDICTOR_RESOURCE_EXHAUSTED"),
    ):
        with pytest.raises(PVIError) as error:
            translate_cuda_error(exc)
        assert error.value.code == code and error.value.__cause__ is exc
    assert translate_cuda_error(EPFail("CPU kernel failed")) is None
    assert translate_cuda_error(RuntimeError("invalid CUDA tensor dimensions")) is None
