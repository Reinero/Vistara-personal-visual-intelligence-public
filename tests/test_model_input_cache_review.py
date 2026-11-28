"""Independent P5 cache failure probes. No real model weights or user files."""

import hashlib
import io
import json
import os
import struct
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version

import numpy as np
import pytest
from PIL import Image

from pvi_core.kernel.tag_types import canonical
from pvi_core.kernel.types import PVIError
from pvi_core.vision.adapters.input_cache import INDEX_RESERVE, MAGIC, ModelInputCache


def manifest():
    return {
        "adapter_id": "onnx-tagger-v1",
        "tagger_id": "cache-review",
        "revision": "1",
        "weights": {"path": "unused", "sha256": "1" * 64},
        "labels": {"path": "unused", "sha256": "2" * 64},
        "preprocess": {"size": 32, "layout": "NHWC", "color": "BGR", "normalization": "RAW255"},
        "runtime_versions": {n: version(n) for n in ("numpy", "Pillow")},
    }


def raw(color="red"):
    out = io.BytesIO()
    Image.new("RGB", (17, 13), color).save(out, format="PNG")
    return out.getvalue()


def producer(value=3):
    return np.full((1, 32, 32, 3), value, dtype=np.float32)


def populate(cache, color="red"):
    array, proof = cache.get_or_prepare(raw(color), manifest(), producer)
    path = cache.root / (proof["cache_key"] + ".input")
    assert path.exists() and cache.last_status == "MISS"
    return array, proof, path


@pytest.mark.parametrize(
    "damage", ["oversized", "trailing", "nonfinite", "shape", "dtype", "identity", "header"]
)
def test_corrupt_owned_payload_recomputes_exactly_once(tmp_path, damage):
    cache = ModelInputCache(tmp_path)
    wanted, proof, path = populate(cache)
    frame = path.read_bytes()
    offset = len(MAGIC) + 4
    length = struct.unpack(">I", frame[len(MAGIC) : offset])[0]
    header = json.loads(frame[offset : offset + length])
    data = wanted.tobytes()
    if damage == "oversized":
        data = bytes(len(data) * 1000)
    elif damage == "nonfinite":
        bad = wanted.copy()
        bad.flat[0] = np.nan
        data = bad.tobytes()
        header["evidence"]["input_sha256"] = hashlib.sha256(data).hexdigest()
    elif damage == "shape":
        header["evidence"]["shape"] = [1, 100000, 100000, 3]
    elif damage == "dtype":
        header["evidence"]["dtype"] = "O"
    elif damage == "identity":
        header["evidence"]["asset_sha256"] = "f" * 64
    encoded = canonical(header).encode()
    replacement = MAGIC + struct.pack(">I", len(encoded)) + encoded + zlib.compress(data)
    if damage == "trailing":
        replacement += zlib.compress(data)
    elif damage == "header":
        replacement = MAGIC + struct.pack(">I", 16385) + b"{}"
    path.write_bytes(replacement)
    calls = []
    recovered, after = cache.get_or_prepare(raw(), manifest(), lambda: calls.append(1) or producer())
    assert calls == [1] and cache.last_status == "MISS"
    assert recovered.tobytes() == wanted.tobytes() and after == proof
    hit, _ = cache.get_or_prepare(raw(), manifest(), lambda: pytest.fail("hit must not preprocess"))
    assert hit.tobytes() == wanted.tobytes()


def test_lru_and_ttl_do_not_touch_unknown_files(tmp_path):
    cache = ModelInputCache(tmp_path, max_entries=2, ttl_seconds=100)
    _, _, a = populate(cache, "red")
    _, _, b = populate(cache, "blue")
    cache.get_or_prepare(raw("red"), manifest(), lambda: pytest.fail("red must hit"))
    marker = cache.root / "user-not-cache.txt"
    marker.write_bytes(b"untouched")
    _, _, c = populate(cache, "green")
    assert a.exists() and c.exists() and not b.exists()
    index = json.loads((cache.root / "access.json").read_text())
    index["access"] = {key: time.time() - 101 for key in index["access"]}
    (cache.root / "access.json").write_text(json.dumps(index))
    calls = []
    cache.get_or_prepare(raw("green"), manifest(), lambda: calls.append(1) or producer())
    assert calls == [1] and not a.exists() and marker.read_bytes() == b"untouched"


def test_orphan_tmp_and_unknown_bytes_cannot_bypass_quota(tmp_path):
    cache = ModelInputCache(tmp_path, max_bytes=INDEX_RESERVE + 1000)
    cache.root.mkdir()
    orphan = cache.root / "abandoned.tmp"
    orphan.write_bytes(bytes(900))
    unknown = cache.root / "do-not-delete.txt"
    unknown.write_bytes(b"untouched")
    value, _ = cache.get_or_prepare(raw(), manifest(), producer)
    assert np.array_equal(value, producer()) and cache.last_status == "BYPASS_QUOTA"
    assert not list(cache.root.glob("*.input"))
    assert orphan.stat().st_size == 900 and unknown.read_bytes() == b"untouched"


def test_producer_error_not_swallowed_or_retried(tmp_path):
    cache = ModelInputCache(tmp_path)
    calls = []

    def fail():
        calls.append(1)
        raise OSError("decoder failure")

    with pytest.raises(PVIError) as exc:
        cache.get_or_prepare(raw(), manifest(), fail)
    assert exc.value.code == "PREDICTION_INPUT_UNSUPPORTED" and calls == [1]


def test_storage_failure_keeps_exact_result_without_second_preprocess(tmp_path, monkeypatch):
    cache = ModelInputCache(tmp_path)
    calls = []

    def disk_failed(*args):
        raise OSError("synthetic full disk")

    monkeypatch.setattr(cache, "_atomic", disk_failed)
    array, proof = cache.get_or_prepare(raw(), manifest(), lambda: calls.append(1) or producer())
    assert calls == [1] and cache.last_status == "BYPASS_WRITE"
    assert array.tobytes() == producer().tobytes()
    assert proof["input_sha256"] == hashlib.sha256(array.tobytes()).hexdigest()


def test_same_key_concurrent_callers_publish_once(tmp_path):
    caches = [ModelInputCache(tmp_path), ModelInputCache(tmp_path)]
    calls = []

    def make():
        calls.append(1)
        time.sleep(0.03)
        return producer()

    with ThreadPoolExecutor(max_workers=2) as pool:
        values = list(pool.map(lambda c: c.get_or_prepare(raw(), manifest(), make), caches))
    assert calls == [1]
    assert sorted(c.last_status for c in caches) == ["HIT", "MISS"]
    assert values[0][1] == values[1][1]
    assert len(list(caches[0].root.glob("*.input"))) == 1


def test_dangling_lock_symlink_must_not_create_external_target(tmp_path):
    cache = ModelInputCache(tmp_path / "owned")
    cache.root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "must-not-be-created"
    try:
        os.symlink(target, cache.root / ".cache.lock")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    value, _ = cache.get_or_prepare(raw(), manifest(), producer)
    assert np.array_equal(value, producer())
    assert not target.exists(), "FileLock followed a dangling cache lock symlink outside owned root"


def test_smaller_entry_limit_is_enforced_even_on_hit(tmp_path):
    cache = ModelInputCache(tmp_path, max_entries=2)
    populate(cache, "red")
    populate(cache, "blue")
    smaller = ModelInputCache(tmp_path, max_entries=1)
    smaller.get_or_prepare(raw("blue"), manifest(), producer)
    assert len(list(cache.root.glob("*.input"))) <= 1


def test_valid_payload_hardlink_is_not_read_or_rewritten(tmp_path):
    cache = ModelInputCache(tmp_path / "data")
    _, _, entry = populate(cache)
    outside = tmp_path / "outside-input.bin"
    original = entry.read_bytes()
    outside.write_bytes(original)
    entry.unlink()
    os.link(outside, entry)
    calls = []
    value, _ = cache.get_or_prepare(raw(), manifest(), lambda: calls.append(1) or producer())
    assert calls == [1] and cache.last_status == "BYPASS_UNSAFE_PATH"
    assert np.array_equal(value, producer())
    assert outside.read_bytes() == original and entry.exists()


def test_source_model_and_preprocess_identities_cannot_cross_hit(tmp_path):
    import copy

    cache = ModelInputCache(tmp_path)
    a, proof, _ = populate(cache)
    m = manifest()
    m["revision"] = "new-model-revision"
    calls = []
    _, changed = cache.get_or_prepare(raw(), m, lambda: calls.append(1) or producer())
    assert calls == [1] and changed["cache_key"] != proof["cache_key"]
    assert changed["input_sha256"] == proof["input_sha256"]
    m = copy.deepcopy(manifest())
    m["preprocess"]["color"] = "RGB"
    _, changed2 = cache.get_or_prepare(raw(), m, lambda: calls.append(1) or producer())
    assert calls == [1, 1] and changed2["preprocess_fingerprint"] != proof["preprocess_fingerprint"]
    alternative = io.BytesIO()
    Image.new("RGB", (17, 13), "red").save(alternative, format="PNG", compress_level=0)
    other = alternative.getvalue()
    assert hashlib.sha256(other).digest() != hashlib.sha256(raw()).digest()
    _, changed3 = cache.get_or_prepare(other, manifest(), lambda: calls.append(1) or producer())
    assert len(calls) == 3 and changed3["cache_key"] != proof["cache_key"]
    assert changed3["input_sha256"] == hashlib.sha256(a.tobytes()).hexdigest()


def test_runtime_mismatch_does_not_grant_existing_cached_input(tmp_path):
    cache = ModelInputCache(tmp_path)
    populate(cache)
    changed = manifest()
    changed["runtime_versions"]["numpy"] = "not-the-runtime"
    with pytest.raises(PVIError) as exc:
        cache.get_or_prepare(raw(), changed, lambda: pytest.fail("must reject before preprocessing"))
    assert exc.value.code == "MODEL_RUNTIME_MISMATCH"
