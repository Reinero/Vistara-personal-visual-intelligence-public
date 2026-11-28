"""P5 runtime drift must fail before a cached float32 input can mask it."""
import io

import pytest
from PIL import Image

from pvi_core.kernel.types import PVIError


@pytest.fixture
def pixai_runtime():
    torch = pytest.importorskip("torch")
    pytest.importorskip("torchvision")
    old_dtype, old_threads = torch.get_default_dtype(), torch.get_num_threads()
    torch.set_default_dtype(torch.float32)
    torch.set_num_threads(4)
    try:
        yield torch
    finally:
        torch.set_default_dtype(old_dtype)
        torch.set_num_threads(old_threads)


def raw():
    out = io.BytesIO()
    Image.new("RGBA", (37, 21), (17, 129, 231, 103)).save(out, format="PNG")
    return out.getvalue()


@pytest.mark.parametrize("mode", ["hit", "miss", "disabled"])
def test_pixai_nonfloat32_default_cannot_hide_behind_cache(tmp_path, pixai_runtime, mode):
    from test_model_input_equivalence import preprocessing_manifest

    from pvi_core.vision.adapters.input_cache import ModelInputCache
    from pvi_core.vision.adapters.pixai_tagger import preprocess_image

    torch = pixai_runtime
    manifest = preprocessing_manifest("pixai-local-v1")
    content = raw()
    cache = ModelInputCache(tmp_path, enabled=mode != "disabled")
    calls = []

    def produce():
        calls.append(torch.get_default_dtype())
        return preprocess_image(content, 1008).numpy()

    if mode == "hit":
        initial, _ = cache.get_or_prepare(content, manifest, produce)
        assert initial.dtype.str == "<f4" and cache.last_status == "MISS"
        calls.clear()
    torch.set_default_dtype(torch.float64)
    # Real torchvision/PixAI preprocessing, not a fake producer or monkeypatched dtype.
    assert preprocess_image(content, 1008).dtype == torch.float64
    with pytest.raises(PVIError) as exc:
        cache.get_or_prepare(content, manifest, produce)
    assert exc.value.code == "MODEL_RUNTIME_MISMATCH"
    assert calls == [], "runtime guard must precede producer even when persistence is disabled"


def test_pixai_runtime_identity_records_default_dtype(pixai_runtime):
    from test_model_input_equivalence import preprocessing_manifest

    from pvi_core.vision.adapters.input_cache import input_identity

    _, recipe = input_identity(raw(), preprocessing_manifest("pixai-local-v1"))
    assert recipe["runtime"]["torch_default_dtype"] == "torch.float32"
