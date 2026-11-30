# ruff: noqa: F811
"""Adversarial synthetic cases; never loads production weights or user pictures."""

import copy
import gc
import io
import json
import weakref
from pathlib import Path

import pytest
from PIL import Image
from test_pixai_adapter import local_model, png  # noqa: F401

from pvi_core.kernel.types import PVIError
from pvi_core.vision.adapters.pixai_tagger import PixaiTagger, preprocess_image
from pvi_core.vision.pixai_contract import architecture_bytes
from pvi_core.vision.tagging import file_hash


@pytest.mark.parametrize("mode,size", [("RGB", (9, 5)), ("RGBA", (5, 9)), ("L", (7, 7)), ("P", (5, 11))])
def test_preprocess_reference_and_odd_padding(mode, size):
    torch = pytest.importorskip("torch")
    pytest.importorskip("torchvision")
    from torchvision.transforms import functional as tf

    im = Image.new(mode, size)
    # Nonuniform pixels detect RGB order, interpolation, crop and offset differences.
    for y in range(size[1]):
        for x in range(size[0]):
            im.putpixel(
                (x, y),
                (x * 23 % 256, y * 31 % 256, 80, 128)
                if mode == "RGBA"
                else (x * 23 % 256, y * 31 % 256, 80)
                if mode == "RGB"
                else (x * 23 + y * 31) % 256,
            )
    raw = io.BytesIO()
    im.save(raw, format="PNG")
    if im.mode != "RGB":
        rgba = im.convert("RGBA")
        base = Image.new("RGBA", im.size, "white")
        base.alpha_composite(rgba)
        im = base.convert("RGB")
    # Standalone formula from pinned upstream rescale_pad, no pipeline import/exec.
    expected = tf.to_tensor(im)
    h, w = expected.shape[-2:]
    r = min(56 / h, 56 / w)
    nh, nw = int(h * r), int(w * r)
    expected = tf.resize(expected, [nh, nw])
    ph, pw = 56 - nh, 56 - nw
    expected = tf.pad(expected, [pw // 2, ph // 2, pw - pw // 2, ph - ph // 2], 0)
    expected = tf.normalize(expected, [0.5] * 3, [0.5] * 3).unsqueeze(0)
    assert torch.equal(preprocess_image(raw.getvalue(), 56), expected)


def test_exif_transpose_before_resize():
    torch = pytest.importorskip("torch")
    pytest.importorskip("torchvision")
    image = Image.new("RGB", (5, 9), "black")
    image.putpixel((0, 0), (255, 0, 0))
    exif = Image.Exif()
    exif[274] = 6
    raw = io.BytesIO()
    image.save(raw, format="PNG", exif=exif)
    target = io.BytesIO()
    image.transpose(Image.Transpose.ROTATE_270).save(target, format="PNG")
    assert torch.equal(preprocess_image(raw.getvalue(), 56), preprocess_image(target.getvalue(), 56))


def test_bad_image_and_animated_input_follow_shared_format_policy():
    torch = pytest.importorskip("torch")
    pytest.importorskip("torchvision")
    first = Image.new("RGB", (5, 5), "red")
    second = Image.new("RGB", (5, 5), "blue")
    gif, apng, still = io.BytesIO(), io.BytesIO(), io.BytesIO()
    first.save(gif, format="GIF", save_all=True, append_images=[second])
    first.save(apng, format="PNG", save_all=True, append_images=[second])
    first.save(still, format="PNG")
    assert torch.equal(preprocess_image(gif.getvalue(), 56), preprocess_image(still.getvalue(), 56))
    for raw, reason in [(b"not an image", "IMAGE_DECODE_FAILED"), (apng.getvalue(), "ANIMATED_IMAGE_UNSUPPORTED")]:
        with pytest.raises(PVIError) as exc:
            preprocess_image(raw, 56)
        assert exc.value.code == reason


@pytest.mark.parametrize("bad_output", ["short", "nan", "inf"])
def test_bad_output_never_reaches_artifact(local_model, bad_output):
    import torch

    c, reg, m, *_ = local_model
    predictor = PixaiTagger(m)

    class Bad(torch.nn.Module):
        def forward(self, x):
            return torch.tensor([[0.0, 1.0]] if bad_output == "short" else [[0.0, float(bad_output), 1.0]])

    predictor.model = Bad()
    with pytest.raises(PVIError) as exc:
        c.taggers.prepare_output(
            {"asset_id": "synthetic", "sha256": "0" * 64}, reg["fingerprint"], m, predictor.predict(png())
        )
    assert exc.value.code == "PREDICTION_OUTPUT_INVALID"
    assert not (c.settings.data_dir / "tag-predictions").exists()
    predictor.close()


def test_predict_oom_cause_does_not_retain_tensor_and_can_resume(local_model):
    import torch

    _, _, m, *_ = local_model
    predictor = PixaiTagger(m)
    references = []

    class Once(torch.nn.Module):
        def forward(self, x):
            if not references:
                references.append(weakref.ref(x))
                raise torch.cuda.OutOfMemoryError("synthetic OOM")
            return torch.zeros((1, 3))

    predictor.model = Once()
    with pytest.raises(PVIError) as held:
        predictor.predict(png())
    assert held.value.code == "PREDICTOR_RESOURCE_EXHAUSTED"
    gc.collect()
    assert references[0]() is None  # keep exception alive deliberately
    assert predictor.predict(png()) == [0.0, 0.0, 0.0]
    predictor.close()


def test_cleanup_error_does_not_replace_constructor_failure(local_model, monkeypatch):
    _, _, m, *_ = local_model
    Path(m["weights"]["path"]).write_bytes(b"broken")
    m = copy.deepcopy(m)
    m["weights"]["sha256"] = file_hash(Path(m["weights"]["path"]))

    def broken_close(self):
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(PixaiTagger, "close", broken_close)
    with pytest.raises(PVIError) as exc:
        PixaiTagger(m)
    assert exc.value.code == "MODEL_MANIFEST_CHANGED"


def test_bounded_configuration_and_invalid_json(local_model, tmp_path):
    c, _, m, path, *_ = local_model
    large = tmp_path / "large.json"
    large.write_bytes(b" " * (4 * 1024 * 1024 + 2))
    with pytest.raises(PVIError) as exc:
        architecture_bytes(large)
    assert exc.value.code == "MODEL_MANIFEST_INVALID"
    config = Path(m["architecture"]["path"])
    config.write_bytes(b"bad json")
    changed = json.loads(path.read_text())
    changed["architecture"]["sha256"] = file_hash(config)
    path.write_text(json.dumps(changed))
    with pytest.raises(PVIError) as exc:
        c.taggers.register(path)
    assert exc.value.code == "MODEL_MANIFEST_INVALID"


def test_same_asset_cannot_reuse_output_under_changed_runtime(local_model):
    c, reg, m, path, *_ = local_model
    asset = {"asset_id": "synthetic", "sha256": "0" * 64}
    row = c.taggers.prepare_output(asset, reg["fingerprint"], m, [0.0, 1.0, 2.0])
    changed = json.loads(path.read_text())
    changed["revision"] = "tiny-v2"
    changed["runtime_versions"]["torch"] = "different-runtime"
    path.write_text(json.dumps(changed))
    second = c.taggers.register(path)
    assert second["fingerprint"] != reg["fingerprint"]
    with c.store.read() as tx:
        with pytest.raises(PVIError) as exc:
            c.taggers.validated_output(tx, row, asset, second["fingerprint"])
        assert exc.value.code == "TAG_ARTIFACT_INVALID"


def test_onnx_session_released_idempotently():
    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger

    class Session:
        pass

    instance = object.__new__(OnnxTagger)
    instance.session = Session()
    ref = weakref.ref(instance.session)
    instance.close()
    instance.close()
    assert ref() is None


def test_wd_white_padding_bgr_raw255_and_probability_not_sigmoid():
    import numpy as np

    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger

    captured = []

    class Session:
        def run(self, _, inputs):
            captured.append(inputs["input"])
            return [np.array([[0.2, 0.9]], dtype=np.float32)]

    predictor = object.__new__(OnnxTagger)
    predictor.session = Session()
    predictor.input = "input"
    predictor.input_cache = None  # Constructor is intentionally bypassed in this legacy math probe.
    predictor.m = {
        "preprocess": {"size": 32, "color": "BGR", "normalization": "RAW255", "layout": "NHWC"},
        "output_dimension": 2,
    }
    scores = predictor.predict(png((16, 32), "RGB", "red"))
    assert scores == pytest.approx([0.2, 0.9])
    assert captured[0].shape == (1, 32, 32, 3)
    assert np.all(captured[0][0, :, :8, :] == 255)
    assert np.all(captured[0][0, :, 8:24, :] == np.array([0, 0, 255]))
    predictor.close()
