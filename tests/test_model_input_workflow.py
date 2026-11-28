"""Production factory and output-priority integration, synthetic ONNX only."""

import hashlib
import json

import pytest
from test_annotations_api import post
from test_auto_tags import queue
from test_auto_tags import tagged as tagged
from test_model_input_equivalence import mean_onnx_manifest

from pvi_core.bootstrap.container import build
from pvi_core.platform.adapters.maintenance import backup, restore
from pvi_core.platform.config import ModelInputsConfig
from services.worker.main import run_worker


@pytest.mark.parametrize("enabled", [False, True])
def test_production_factory_exact_evidence_output_reuse_and_restore(tagged, tmp_path, enabled):
    pytest.importorskip("onnxruntime")
    c, api, _, aid, source, _ = tagged
    original = hashlib.sha256((source / "one.png").read_bytes()).hexdigest()
    manifest = mean_onnx_manifest(tmp_path / "real-synthetic-model")
    manifest.pop("label_data")
    path = tmp_path / "real-synthetic-model" / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    model = c.taggers.register(path)
    vocabulary = tmp_path / "p5-vocabulary.json"
    vocabulary.write_text(
        json.dumps(
            {
                "format_version": 1,
                "version": "p5-synthetic-v1",
                "namespace": "synthetic",
                "label_manifest_hash": manifest["labels"]["sha256"],
                "mappings": {},
            }
        ),
        encoding="utf-8",
    )
    c.tags.register_vocabulary(vocabulary)
    settings = c.settings.model_copy(update={"model_inputs": ModelInputsConfig(enabled=enabled)})
    composed = build(settings)
    try:
        # Use the production bootstrap adapter/cache construction, not a test substitute.
        c.tagging.factory = composed.tagging.factory
        c.tagging.runtime_check = composed.tagging.runtime_check

        def profile(threshold):
            return post(
                api,
                "/api/tags/prediction-profiles",
                {
                    "tagger_fingerprint": model["fingerprint"],
                    "vocabulary_pack_version": "p5-synthetic-v1",
                    "policy": {
                        "thresholds": {"general": threshold},
                        "enabled_categories": ["general"],
                        "mutual_exclusions": [],
                        "margin": 0,
                    },
                },
                status=201,
            )

        first = profile(0.5)
        run, _ = queue((c, api, first, aid, source, path))
        run_worker(c, once=True)
        assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"
        with c.store.read() as tx:
            row = c.taggers.cached(tx, original, model["fingerprint"])
            artifact = c.taggers.validated_output(
                tx, row, {"asset_id": aid, "sha256": original}, model["fingerprint"]
            )
        assert artifact["format_version"] == 2
        assert artifact["asset_sha256"] == artifact["input_provenance"]["asset_sha256"] == original
        assert (
            artifact["fingerprint"]
            == artifact["input_provenance"]["model_fingerprint"]
            == model["fingerprint"]
        )
        assert artifact["input_provenance"]["shape"] == [1, 448, 448, 3]
        cache_dir = settings.data_dir / "model-input-cache"
        cached = list(cache_dir.glob("*.input"))
        assert bool(cached) == enabled
        if enabled:
            cached[0].write_bytes(b"cache is disposable, output evidence is not")

        def forbidden(_):
            raise AssertionError("full prediction reuse must not construct a model or consult input cache")

        c.tagging.factory = forbidden
        second = profile(0.1)
        rerun, _ = queue((c, api, second, aid, source, path))
        run_worker(c, once=True)
        assert api.get("/api/tags/prediction-runs/" + rerun["run_id"]).json()["state"] == "SUCCEEDED"
        if enabled:
            assert cached[0].read_bytes() == b"cache is disposable, output evidence is not"
        dest = tmp_path / "backup"
        backup(c.store, settings.data_dir, dest)
        saved = json.loads((dest / "manifest.json").read_text())
        assert saved["format_version"] == 4
        assert not any("model-input-cache" in ref for ref in saved["files"])
        restored = tmp_path / "restored"
        restore(dest, restored)
        reader = build(settings.model_copy(update={"data_dir": restored}))
        try:
            with reader.store.read() as tx:
                restored_row = reader.taggers.cached(tx, original, model["fingerprint"])
                assert (
                    reader.taggers.validated_output(
                        tx, restored_row, {"asset_id": aid, "sha256": original}, model["fingerprint"]
                    )
                    == artifact
                )
            assert not (restored / "model-input-cache").exists()
        finally:
            reader.store.engine.dispose()
        assert hashlib.sha256((source / "one.png").read_bytes()).hexdigest() == original
    finally:
        composed.store.engine.dispose()
