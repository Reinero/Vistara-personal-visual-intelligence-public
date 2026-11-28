"""Synthetic fixture only; never registered by production bootstrap."""

import hashlib
import json
from pathlib import Path


class SyntheticTagger:
    def __init__(self, manifest):
        self.manifest = manifest

    def predict(self, raw):
        return [0.2, 0.9]


def register_synthetic_tagger(
    c, root, label_count=2, tagger_id="synthetic-test-only", version="synthetic-v1"
):
    assert 2 <= label_count <= 50000
    root = Path(root) / "synthetic-tagger"
    root.mkdir(parents=True, exist_ok=True)
    weights = root / "model.onnx"
    weights.write_bytes(
        b"synthetic test weights; not an executable ONNX model"
        + (tagger_id.encode() if tagger_id != "synthetic-test-only" else b"")
    )
    labels = root / "labels.json"
    labels.write_text(
        json.dumps(
            [
                {"label_id": "0", "name": "blue_sky", "category": "general"},
                {"label_id": "1", "name": "test_shape", "category": "general"},
            ]
            + [
                {"label_id": str(i), "name": f"label_{i}", "category": "general"}
                for i in range(2, label_count)
            ]
        ),
        encoding="utf-8",
    )
    manifest = {
        "format_version": 1,
        "tagger_id": tagger_id,
        "revision": "1",
        "adapter_id": "onnx-tagger-v1",
        "weights": {"path": "model.onnx", "sha256": hashlib.sha256(weights.read_bytes()).hexdigest()},
        "labels": {"path": "labels.json", "sha256": hashlib.sha256(labels.read_bytes()).hexdigest()},
        "preprocess": {"size": 448, "layout": "NHWC", "color": "BGR", "normalization": "RAW255"},
        "output_type": "probabilities",
        "output_dimension": label_count,
        "license_ref": "synthetic fixture",
        "runtime": "onnxruntime-cpu-v1",
        "runtime_versions": {"onnxruntime": "synthetic", "numpy": "synthetic", "Pillow": "synthetic"},
        "default_thresholds": {"general": 0.5},
    }
    path = root / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    registered = c.taggers.register(path)
    vocabulary = {
        "format_version": 1,
        "version": version,
        "namespace": "synthetic",
        "label_manifest_hash": manifest["labels"]["sha256"],
        "mappings": {},
    }
    vp = root / "vocabulary.json"
    vp.write_text(json.dumps(vocabulary), encoding="utf-8")
    c.tags.register_vocabulary(vp)
    return registered, path, vp
