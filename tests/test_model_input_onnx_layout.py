"""P5 real ORT seam: canonical cache layout must preserve non-C legacy feeds."""

import hashlib
import json

import pytest


@pytest.mark.parametrize(
    "layout,color,normalization",
    [
        ("NCHW", "RGB", "IMAGENET"),
        ("NHWC", "RGB", "UNIT"),
        ("NCHW", "BGR", "RAW255"),
    ],
)
def test_actual_onnx_noncontiguous_and_cached_inputs_have_identical_outputs(
    tmp_path, layout, color, normalization
):
    np = pytest.importorskip("numpy")
    onnx = pytest.importorskip("onnx")
    pytest.importorskip("onnxruntime")
    from model_input_reference import image_cases
    from onnx import TensorProto, helper
    from test_model_input_equivalence import preprocessing_manifest

    from pvi_core.vision.adapters.input_cache import ModelInputCache
    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger

    size = 64
    shape = [1, 3, size, size] if layout == "NCHW" else [1, size, size, 3]
    axes = [2, 3] if layout == "NCHW" else [1, 2]
    divisor = 255.0 if normalization == "RAW255" else 1.0
    graph = helper.make_graph(
        [
            helper.make_node("ReduceMean", ["input"], ["mean"], axes=axes, keepdims=0),
            helper.make_node("Div", ["mean", "scale"], ["normalized"]),
            helper.make_node("Sigmoid", ["normalized"], ["output"]),
        ],
        "actual-layout-channel-means",
        [helper.make_tensor_value_info("input", TensorProto.FLOAT, shape)],
        [helper.make_tensor_value_info("output", TensorProto.FLOAT, [1, 3])],
        initializer=[helper.make_tensor("scale", TensorProto.FLOAT, [1], [divisor])],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    model.ir_version = 8
    weights = tmp_path / "layout.onnx"
    onnx.save(model, weights)
    manifest = preprocessing_manifest("onnx-tagger-v1", size)
    manifest["preprocess"].update(layout=layout, color=color, normalization=normalization)
    manifest["weights"] = {
        "path": str(weights),
        "sha256": hashlib.sha256(weights.read_bytes()).hexdigest(),
    }
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(manifest["label_data"]), encoding="utf-8")
    manifest["labels"] = {
        "path": str(labels),
        "sha256": hashlib.sha256(labels.read_bytes()).hexdigest(),
    }

    class ObservedSession:
        def __init__(self, session):
            self.session = session
            self.observed = []

        def run(self, outputs, inputs):
            value = inputs["input"]
            self.observed.append(
                {
                    "shape": value.shape,
                    "strides": value.strides,
                    "c_contiguous": value.flags.c_contiguous,
                    "bytes": value.tobytes(order="C"),
                }
            )
            # Delegate the original actual array/strides unchanged to the real runtime.
            return self.session.run(outputs, inputs)

    plain = OnnxTagger(manifest)
    cached = OnnxTagger(manifest, input_cache=ModelInputCache(tmp_path / "cache", enabled=True))
    plain.session = ObservedSession(plain.session)
    cached.session = ObservedSession(cached.session)
    try:
        outputs = []
        images = image_cases()
        for name in ("rgb_odd", "rgba_varying_alpha", "jpeg_exif_6"):
            baseline = plain.predict(images[name])
            miss = cached.predict(images[name])
            miss_proof = dict(cached.input_evidence)
            hit = cached.predict(images[name])
            assert len(hit) == 3
            assert np.asarray(baseline).tobytes() == np.asarray(miss).tobytes()
            assert np.asarray(baseline).tobytes() == np.asarray(hit).tobytes()
            assert miss_proof == cached.input_evidence
            before = plain.session.observed[-1]
            first, second = cached.session.observed[-2:]
            assert before["shape"] == first["shape"] == second["shape"] == tuple(shape)
            assert before["bytes"] == first["bytes"] == second["bytes"]
            assert first["c_contiguous"] and second["c_contiguous"]
            if layout == "NCHW":
                assert not before["c_contiguous"]
                assert before["strides"] != first["strides"]
            else:
                assert before["c_contiguous"]
            outputs.append(hit)
        assert outputs[0] != outputs[1]  # Not a Constant or saturated fixture.
    finally:
        plain.close()
        cached.close()
