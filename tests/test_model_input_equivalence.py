"""P5 numerical equivalence against frozen pre-cache code; synthetic data only."""

import hashlib
import io
import json
from importlib.metadata import version

import pytest
from PIL import Image

from pvi_core.kernel.tag_types import checksum
from pvi_core.vision.tagging import content_identity


def preprocessing_manifest(adapter, size=None):
    """No real weights: used only for input identity/CPU preprocessing tests."""
    pixai = adapter == "pixai-local-v1"
    packages = (
        ("torch", "torchvision", "timm", "transformers", "safetensors", "numpy", "Pillow")
        if pixai
        else ("onnxruntime", "numpy", "Pillow")
    )
    result = {
        "format_version": 1,
        "adapter_id": adapter,
        "tagger_id": "synthetic-preprocessing-only",
        "revision": "baseline-03f1f14",
        "weights": {"path": "SYNTHETIC-NOT-LOADED", "sha256": "a" * 64},
        "labels": {"path": "SYNTHETIC-NOT-LOADED", "sha256": "b" * 64},
        "preprocess": {
            "size": size or (1008 if pixai else 448),
            "layout": "NCHW" if pixai else "NHWC",
            "color": "RGB" if pixai else "BGR",
            "normalization": "HALF_MEAN_STD" if pixai else "RAW255",
            "alpha": "WHITE",
            "exif": "TRANSPOSE",
            "resize": "TENSOR_BILINEAR_ZERO_PAD" if pixai else "PAD_BICUBIC",
        },
        "runtime": "torch-pixai-local-v1" if pixai else "onnxruntime-cpu-v1",
        "runtime_versions": {name: version(name) for name in packages},
        "output_type": "logits" if pixai else "probabilities",
        "output_dimension": 3,
        "license_ref": "synthetic",
        "default_thresholds": {"general": 0.5},
        "label_data": [{"label_id": str(i), "name": f"channel{i}", "category": "general"} for i in range(3)],
    }
    if pixai:
        result.update(
            architecture={"path": "SYNTHETIC-NOT-LOADED", "sha256": "c" * 64},
            implementation="pixai-9fe10add-local-v1",
            device="cpu",
            dtype="float32",
            cuda_capability=None,
        )
    return result


@pytest.fixture(scope="module")
def generated_images():
    pytest.importorskip("numpy")
    from model_input_reference import image_cases

    return image_cases()


@pytest.fixture(scope="module")
def torch_runtime():
    torch = pytest.importorskip("torch")
    pytest.importorskip("torchvision")
    old = torch.get_num_threads()
    torch.set_num_threads(4)
    yield torch
    torch.set_num_threads(old)


CASES = [
    "rgb_odd",
    "rgba_varying_alpha",
    "palette_transparency",
    "rgb_srgb_icc",
    "rgb_lab_icc_ignored",
    "jpeg_exif_6",
    "jpeg_cmyk",
    "gray16",
    "thin_1x64",
]


def assert_exact(actual, expected):
    import numpy as np

    assert actual.shape == expected.shape
    assert actual.dtype == expected.dtype == np.dtype("float32")
    assert np.isfinite(actual).all()
    assert actual.tobytes(order="C") == expected.tobytes(order="C")


@pytest.mark.parametrize("name", CASES)
def test_wd_actual_feed_matches_frozen_reference(generated_images, name):
    np = pytest.importorskip("numpy")
    from model_input_reference import wd_reference

    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger

    raw = generated_images[name]
    p = {"size": 448, "layout": "NHWC", "color": "BGR", "normalization": "RAW255"}

    class Capture:
        feed = None

        def run(self, outputs, inputs):
            self.feed = inputs["input"].copy(order="C")
            return [np.zeros((1, 3), dtype=np.float32)]

    adapter = OnnxTagger.__new__(OnnxTagger)
    adapter.m = {"preprocess": p, "output_dimension": 3}
    adapter.input, adapter.session, adapter.input_cache = "input", Capture(), None
    adapter.predict(raw)
    assert_exact(adapter.session.feed, wd_reference(raw, p))


@pytest.mark.parametrize("name", CASES)
def test_pixai_1008_matches_frozen_reference(generated_images, torch_runtime, name):
    from model_input_reference import pixai_reference

    from pvi_core.vision.adapters.pixai_tagger import preprocess_image

    actual = preprocess_image(generated_images[name], 1008)
    expected = pixai_reference(generated_images[name], 1008)
    assert torch_runtime.equal(actual, expected)
    assert_exact(actual.numpy(), expected.numpy())


@pytest.mark.parametrize(
    "layout,color,normalization",
    [("NCHW", "RGB", "IMAGENET"), ("NHWC", "RGB", "UNIT"), ("NCHW", "BGR", "RAW255")],
)
def test_onnx_declared_recipe_variants_still_match_baseline(generated_images, layout, color, normalization):
    np = pytest.importorskip("numpy")
    from model_input_reference import wd_reference

    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger

    p = {"size": 64, "layout": layout, "color": color, "normalization": normalization}

    class Capture:
        def run(self, outputs, inputs):
            self.value = inputs["input"].copy(order="C")
            return [np.zeros((1, 3), dtype=np.float32)]

    adapter = OnnxTagger.__new__(OnnxTagger)
    adapter.m = {"preprocess": p, "output_dimension": 3}
    adapter.input = "input"
    adapter.session = Capture()
    adapter.input_cache = None
    adapter.predict(generated_images["rgba_varying_alpha"])
    assert_exact(adapter.session.value, wd_reference(generated_images["rgba_varying_alpha"], p))


@pytest.mark.parametrize("family", ["onnx-tagger-v1", "pixai-local-v1"])
def test_cache_roundtrip_preserves_every_cpu_input_bit(tmp_path, generated_images, torch_runtime, family):
    from model_input_reference import pixai_reference, wd_reference

    from pvi_core.vision.adapters.input_cache import ModelInputCache

    m = preprocessing_manifest(family)
    cache = ModelInputCache(tmp_path / "cache", enabled=True)
    for raw in generated_images.values():
        expected = (
            pixai_reference(raw, 1008).numpy()
            if family == "pixai-local-v1"
            else wd_reference(raw, m["preprocess"])
        )
        count = 0

        def produce():
            nonlocal count
            count += 1
            return expected.copy()

        first, evidence = cache.get_or_prepare(raw, m, produce)
        second, reused = cache.get_or_prepare(raw, m, produce)
        assert count == 1
        assert_exact(first, expected)
        assert_exact(second, expected)
        assert evidence == reused
        assert evidence["asset_sha256"] == hashlib.sha256(raw).hexdigest()
        assert evidence["model_fingerprint"] == checksum(content_identity(m))
        assert evidence["input_sha256"] == hashlib.sha256(expected.tobytes(order="C")).hexdigest()
        if family == "pixai-local-v1":
            # CPU casts prove the unchanged conversion boundary, not GPU execution.
            for dtype in (torch_runtime.float16, torch_runtime.bfloat16):
                assert torch_runtime.equal(
                    torch_runtime.from_numpy(second).to(dtype), torch_runtime.from_numpy(expected).to(dtype)
                )


def mean_onnx_manifest(root, size=448):
    """A real, input-dependent graph, never a Constant-output equivalence shortcut."""
    onnx = pytest.importorskip("onnx")
    from onnx import TensorProto, helper

    root.mkdir(parents=True, exist_ok=True)
    scale = helper.make_tensor("scale", TensorProto.FLOAT, [1], [255.0])
    graph = helper.make_graph(
        [
            helper.make_node("ReduceMean", ["input"], ["mean"], axes=[1, 2], keepdims=0),
            helper.make_node("Div", ["mean", "scale"], ["normalized"]),
            helper.make_node("Sigmoid", ["normalized"], ["output"]),
        ],
        "input-dependent-channel-means",
        [helper.make_tensor_value_info("input", TensorProto.FLOAT, [1, size, size, 3])],
        [helper.make_tensor_value_info("output", TensorProto.FLOAT, [1, 3])],
        initializer=[scale],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    model.ir_version = 8
    path = root / "mean.onnx"
    onnx.save(model, path)
    m = preprocessing_manifest("onnx-tagger-v1", size)
    m["weights"] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    labels = root / "labels.json"
    labels.write_text(json.dumps(m["label_data"]), encoding="utf-8")
    m["labels"] = {"path": str(labels), "sha256": hashlib.sha256(labels.read_bytes()).hexdigest()}
    return m


def test_input_dependent_onnx_complete_outputs_are_exact(tmp_path, generated_images):
    np = pytest.importorskip("numpy")
    pytest.importorskip("onnxruntime")
    from pvi_core.vision.adapters.input_cache import ModelInputCache
    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger

    m = mean_onnx_manifest(tmp_path / "model")
    plain = OnnxTagger(m)
    cached = OnnxTagger(m, input_cache=ModelInputCache(tmp_path / "data", enabled=True))
    try:
        outputs = []
        for name in ("rgb_odd", "rgba_varying_alpha", "jpeg_exif_6"):
            raw = generated_images[name]
            baseline = plain.predict(raw)
            miss = cached.predict(raw)
            evidence = dict(cached.input_evidence)
            hit = cached.predict(raw)
            assert np.array(baseline).tobytes() == np.array(miss).tobytes() == np.array(hit).tobytes()
            assert cached.input_evidence == evidence
            assert len(hit) == 3 and all(0 <= v <= 1 for v in hit)
            outputs.append(hit)
        assert outputs[0] != outputs[1]  # Fixture graph actually responds to image contents.
    finally:
        plain.close()
        cached.close()


def test_tiny_real_pixai_complete_logits_are_exact(tmp_path, generated_images, torch_runtime):
    from test_pixai_adapter import tiny_bundle

    from pvi_core.bootstrap.container import build
    from pvi_core.platform.config import Settings
    from pvi_core.vision.adapters.input_cache import ModelInputCache
    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger

    path, *_ = tiny_bundle(tmp_path / "model")
    c = build(Settings(data_dir=tmp_path / "registry"), initialize=True)
    try:
        registered = c.taggers.register(path)
        with c.store.read() as tx:
            m = c.taggers.manifest(tx, registered["fingerprint"])
        plain = PixaiTagger(m)
        cached = PixaiTagger(m, input_cache=ModelInputCache(tmp_path / "data", enabled=True))
        try:
            outputs = []
            for name in ("rgb_odd", "rgba_varying_alpha", "jpeg_exif_6"):
                raw = generated_images[name]
                baseline = plain.predict(raw)
                miss = cached.predict(raw)
                evidence = dict(cached.input_evidence)
                hit = cached.predict(raw)
                assert torch_runtime.equal(torch_runtime.tensor(baseline), torch_runtime.tensor(miss))
                assert torch_runtime.equal(torch_runtime.tensor(baseline), torch_runtime.tensor(hit))
                assert cached.input_evidence == evidence
                assert len(hit) == 3
                outputs.append(hit)
            assert outputs[0] != outputs[1]
        finally:
            plain.close()
            cached.close()
    finally:
        c.store.engine.dispose()


def test_baseline_extreme_aspect_and_square_limit_remain_rejected(torch_runtime):
    from model_input_reference import pixai_reference, wd_reference

    from pvi_core.kernel.types import PVIError
    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger
    from pvi_core.vision.adapters.pixai_tagger import preprocess_image

    raw = io.BytesIO()
    Image.new("RGB", (7000, 1), "red").save(raw, format="PNG")
    data = raw.getvalue()
    with pytest.raises(ValueError):
        wd_reference(data, {"size": 448, "layout": "NHWC", "color": "BGR", "normalization": "RAW255"})
    adapter = OnnxTagger.__new__(OnnxTagger)
    adapter.m = {
        "preprocess": {"size": 448, "layout": "NHWC", "color": "BGR", "normalization": "RAW255"},
        "output_dimension": 3,
    }
    adapter.input_cache = None
    with pytest.raises(PVIError, match="方形"):
        adapter.predict(data)
    with pytest.raises(ValueError):
        pixai_reference(data, 1008)
    with pytest.raises(PVIError):
        preprocess_image(data, 1008)
