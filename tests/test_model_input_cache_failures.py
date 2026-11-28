"""Optional cache parsing and Windows directory reparse boundaries."""

import os
import struct
import subprocess

import pytest
from test_model_input_cache_review import manifest, populate, producer, raw

from pvi_core.vision.adapters.input_cache import MAGIC, ModelInputCache


@pytest.mark.parametrize("where", ["payload", "access-index"])
def test_deep_json_cannot_block_valid_original_preprocessing(tmp_path, where):
    cache = ModelInputCache(tmp_path)
    value, proof, path = populate(cache)
    deep = "[" * 1500 + "0" + "]" * 1500
    if where == "payload":
        header = ('{"evidence":' + deep + ',"recipe":{}}').encode()
        path.write_bytes(MAGIC + struct.pack(">I", len(header)) + header + b"broken")
    else:
        (cache.root / "access.json").write_text('{"version":1,"access":' + deep + "}")
    calls = []
    restored, evidence = cache.get_or_prepare(raw(), manifest(), lambda: calls.append(1) or producer())
    assert restored.tobytes() == value.tobytes() and evidence == proof
    assert calls == ([1] if where == "payload" else [])


def test_lower_byte_budget_converges_without_deleting_unknown_files(tmp_path):
    cache = ModelInputCache(tmp_path)
    populate(cache)
    unknown = cache.root / "operator-note.txt"
    unknown.write_bytes(b"keep")
    reduced = ModelInputCache(tmp_path, max_bytes=8)
    value, _ = reduced.get_or_prepare(raw(), manifest(), producer)
    assert value.tobytes() == producer().tobytes()
    assert not list(cache.root.glob("*.input"))
    assert unknown.read_bytes() == b"keep"
    assert sum(p.stat().st_size for p in cache.root.iterdir() if p.name != ".cache.lock") <= 8


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction boundary")
def test_directory_junction_is_rejected_without_writing_target(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "unchanged.txt"
    marker.write_bytes(b"not a cache")
    junction = data / "model-input-cache"
    command = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)], capture_output=True, text=True
    )
    if command.returncode:
        pytest.skip("Junction creation unavailable: " + command.stderr)
    try:
        cache = ModelInputCache(data)
        value, _ = cache.get_or_prepare(raw(), manifest(), producer)
        assert cache.last_status == "BYPASS_UNSAFE_PATH"
        assert value.tobytes() == producer().tobytes()
        assert sorted(p.name for p in outside.iterdir()) == ["unchanged.txt"]
        assert marker.read_bytes() == b"not a cache"
    finally:
        os.rmdir(junction)  # Remove only the junction entry, never its target.


def test_temporary_name_collision_does_not_delete_preexisting_file(tmp_path, monkeypatch):
    from pvi_core.vision.adapters import input_cache

    cache = ModelInputCache(tmp_path)
    cache.root.mkdir()
    occupied = cache.root / "reserved-test-id.tmp"
    occupied.write_bytes(b"preexisting bytes")
    monkeypatch.setattr(input_cache, "uid", lambda: "reserved-test-id")
    value, _ = cache.get_or_prepare(raw(), manifest(), producer)
    assert value.tobytes() == producer().tobytes()
    assert cache.last_status == "BYPASS_WRITE"
    assert occupied.read_bytes() == b"preexisting bytes"
