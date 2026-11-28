import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings
from pvi_core.vision.adapters.transformers_encoder import validate_manifest


def test_manifest_rejects_missing_changed_and_untracked_loader_inputs(tmp_path):
    files = {
        name: hashlib.sha256(b"test").hexdigest()
        for name in ("config.json", "preprocessor_config.json", "vocab.txt", "pytorch_model.bin")
    }
    for name in files:
        (tmp_path / name).write_bytes(b"test")
    manifest = tmp_path / "pvi-model.json"
    manifest.write_text(json.dumps({"kind": "chinese-clip", "files": {}}))
    with pytest.raises(PVIError):
        validate_manifest(tmp_path)
    manifest.write_text(json.dumps({"kind": "chinese-clip", "files": files}))
    assert validate_manifest(tmp_path)["files"] == files
    extra = tmp_path / "model.safetensors"
    extra.write_bytes(b"override")
    with pytest.raises(PVIError):
        validate_manifest(tmp_path)
    extra.unlink()
    (tmp_path / "pytorch_model.bin").write_bytes(b"modified")
    with pytest.raises(PVIError):
        validate_manifest(tmp_path)


def test_concurrent_cold_queries_share_one_encoder(tmp_path, monkeypatch):
    calls = []

    def encoder(*args):
        calls.append(args)
        time.sleep(0.05)
        return object()

    monkeypatch.setattr("pvi_core.vision.adapters.transformers_encoder.TransformersEncoder", encoder)
    c = build(
        Settings(
            data_dir=tmp_path / "data",
            modules={"vision": True},
            encoder={"weights_path": "test", "experimental": True},
        ),
        initialize=True,
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        models = list(pool.map(c.search.factory, ["test"] * 4))
    assert len(calls) == 1
    assert all(model is models[0] for model in models)
    c.store.engine.dispose()
