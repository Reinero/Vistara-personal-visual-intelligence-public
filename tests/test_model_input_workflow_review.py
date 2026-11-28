# ruff: noqa: F811
"""Independent P5 owner seams. Generated image/declared synthetic outputs only."""

import copy

import pytest
from PIL import Image
from test_auto_tags import queue, tagged  # noqa: F401
from test_model_input_provenance import evidence, identity, save_output

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.worker.main import run_worker


def test_atomic_evidence_wins_over_stale_last_call_property(tagged):
    c, asset, fp, manifest = identity(tagged)
    proof = evidence(asset, fp, manifest)
    stale = copy.deepcopy(proof)
    stale["asset_sha256"] = "0" * 64

    class AtomicPredictor:
        input_evidence = stale

        def predict(self, raw):
            raise AssertionError("workflow must use the atomic result")

        def predict_with_evidence(self, raw):
            assert raw == (tagged[4] / "one.png").read_bytes()
            return [0.2, 0.9], proof

    c.tagging.factory = lambda m: AtomicPredictor()
    run, _ = queue(tagged)
    run_worker(c, once=True)
    assert tagged[1].get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"
    with c.store.read() as tx:
        row = c.taggers.cached(tx, asset["sha256"], fp)
        output = c.taggers.validated_output(tx, row, asset, fp)
    assert output["input_provenance"] == proof and output["format_version"] == 2
    assert AtomicPredictor.input_evidence == stale


def test_invalid_atomic_evidence_cannot_borrow_valid_diagnostic_property(tagged):
    c, asset, fp, manifest = identity(tagged)
    proof = evidence(asset, fp, manifest)
    invalid = copy.deepcopy(proof)
    invalid["model_fingerprint"] = "0" * 64

    class WrongCall:
        input_evidence = proof

        def predict_with_evidence(self, raw):
            return [0.2, 0.9], invalid

    c.tagging.factory = lambda m: WrongCall()
    run, _ = queue(tagged)
    run_worker(c, once=True)
    assert tagged[1].get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "FAILED"
    with c.store.read() as tx:
        assert c.taggers.cached(tx, asset["sha256"], fp) is None
    assert not (c.settings.data_dir / "tag-predictions").exists()


def test_legacy_predictor_property_does_not_fabricate_provenance(tagged):
    c, asset, fp, manifest = identity(tagged)

    class Legacy:
        input_evidence = evidence(asset, fp, manifest)

        def predict(self, raw):
            return [0.2, 0.9]

    c.tagging.factory = lambda m: Legacy()
    run, _ = queue(tagged)
    run_worker(c, once=True)
    assert tagged[1].get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"
    with c.store.read() as tx:
        row = c.taggers.cached(tx, asset["sha256"], fp)
        output = c.taggers.validated_output(tx, row, asset, fp)
    assert output["format_version"] == 1 and "input_provenance" not in output


@pytest.mark.parametrize("with_provenance", [False, True])
def test_complete_output_reuse_never_constructs_predictor_or_preprocesses(
    tagged, monkeypatch, with_provenance
):
    c, asset, fp, _ = identity(tagged)
    existing, _ = save_output(tagged, with_provenance)
    before = (c.settings.data_dir / existing["output_ref"]).read_bytes()
    run, _ = queue(tagged)

    def forbidden(*args, **kwargs):
        raise AssertionError("complete output reuse must precede predictor/runtime/preprocessing")

    monkeypatch.setattr(c.tagging, "factory", forbidden)
    monkeypatch.setattr(c.tagging, "runtime_check", forbidden)
    monkeypatch.setattr(c.taggers, "verify", forbidden)
    original = c.assets.original
    reads = []

    def read_source(aid):
        reads.append(aid)
        return original(aid)

    monkeypatch.setattr(c.assets, "original", read_source)
    run_worker(c, once=True)
    assert tagged[1].get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"
    assert reads == [asset["asset_id"]]  # Raw SHA eligibility is retained, not preprocessing.
    assert (c.settings.data_dir / existing["output_ref"]).read_bytes() == before
    with c.store.read() as tx:
        assert c.taggers.cached(tx, asset["sha256"], fp) == existing
    assert not (c.settings.data_dir / "model-input-cache").exists()


def test_complete_output_reuse_still_rejects_changed_original(tagged, monkeypatch):
    c, asset, fp, _ = identity(tagged)
    existing, _ = save_output(tagged, True)
    before = (c.settings.data_dir / existing["output_ref"]).read_bytes()
    run, _ = queue(tagged)
    Image.new("RGB", (30, 40), "red").save(tagged[4] / "one.png")

    def forbidden(*args, **kwargs):
        raise AssertionError("changed originals must never reach prediction")

    monkeypatch.setattr(c.tagging, "factory", forbidden)
    run_worker(c, once=True)
    assert tagged[1].get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "FAILED"
    assert (c.settings.data_dir / existing["output_ref"]).read_bytes() == before
    with c.store.read() as tx:
        assert c.taggers.cached(tx, asset["sha256"], fp) == existing


def test_bootstrap_passes_the_shared_opt_in_cache_to_both_local_adapters(tmp_path, monkeypatch):
    import pvi_core.vision.adapters.onnx_tagger as wd
    import pvi_core.vision.adapters.pixai_tagger as pixai

    captures = []

    class Constructor:
        def __init__(self, manifest, input_cache=None):
            captures.append((manifest["adapter_id"], input_cache))

    monkeypatch.setattr(wd, "OnnxTagger", Constructor)
    monkeypatch.setattr(pixai, "PixaiTagger", Constructor)
    c = build(Settings(data_dir=tmp_path / "data"), initialize=True)
    try:
        assert c.settings.model_inputs.enabled is False
        c.tagging.factory({"adapter_id": "onnx-tagger-v1"})
        c.tagging.factory({"adapter_id": "pixai-local-v1"})
        assert [v[0] for v in captures] == ["onnx-tagger-v1", "pixai-local-v1"]
        assert captures[0][1] is captures[1][1] and captures[0][1] is not None
        assert captures[0][1].enabled is False
        assert not captures[0][1].root.exists()
    finally:
        c.store.engine.dispose()


def test_shared_safety_rejects_a_broken_link_through_existing_asset_entrypoint(tmp_path):
    from pvi_core.assets.adapters.files import has_link

    broken = tmp_path / "broken"
    try:
        broken.symlink_to(tmp_path / "missing", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink privilege unavailable: {exc}")
    assert not broken.exists() and has_link(broken)
