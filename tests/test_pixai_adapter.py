"""Real local architecture, synthetic weights/images; no network or user data."""

import copy
import io
import json
import shutil
from importlib.metadata import version

import pytest
from PIL import Image

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings
from pvi_core.vision.pixai_contract import RUNTIME_PACKAGES, PixaiManifest, read_architecture
from pvi_core.vision.tagging import file_hash


def tiny_bundle(root):
    torch = pytest.importorskip("torch")
    pytest.importorskip("timm")
    from safetensors.torch import save_file

    from pvi_core.vision.adapters.pixai_architecture import ViTDetCls, ViTDetClsConfig

    torch.set_num_threads(2)
    root.mkdir(exist_ok=True)
    config = dict(
        num_classes=3,
        img_size=56,
        patch_size=14,
        in_chans=3,
        embed_dim=32,
        depth=2,
        num_heads=4,
        mlp_ratio=2,
        qkv_bias=True,
        drop_path_rate=0.0,
        norm_layer="LayerNorm",
        act_layer="GELU",
        use_abs_pos=True,
        tile_abs_pos=True,
        rel_pos_blocks=[],
        rel_pos_zero_init=True,
        window_size=2,
        global_att_blocks=[1],
        use_rope=True,
        rope_pt_size=None,
        use_interp_rope=True,
        pretrain_img_size=28,
        pretrain_use_cls_token=True,
        retain_cls_token=False,
        dropout=0.0,
        return_interm_layers=False,
        init_values=None,
        ln_pre=True,
        ln_post=False,
        bias_patch_embed=False,
        use_act_checkpoint=False,
    )
    torch.manual_seed(42)
    model = ViTDetCls(ViTDetClsConfig(**config))
    save_file(model.state_dict(), str(root / "weights.safetensors"))
    config.update(
        tags=["red", "blue", "safe"],
        tags_split=[["general", 2], ["rating", 1]],
        auto_map={"AutoModel": "untrusted.do_not_execute"},
    )
    (root / "config.json").write_text(json.dumps(config))
    labels = [
        dict(label_id=str(i), name=name, category="rating" if i == 2 else "general")
        for i, name in enumerate(config["tags"])
    ]
    (root / "labels.json").write_text(json.dumps(labels))
    m = dict(
        format_version=1,
        tagger_id="synthetic-pixai",
        revision="tiny-v1",
        adapter_id="pixai-local-v1",
        preprocess=dict(size=56),
        output_type="logits",
        output_dimension=3,
        license_ref="synthetic",
        default_thresholds={"general": 0.5, "rating": 0.5},
        runtime="torch-pixai-local-v1",
        runtime_versions={k: version(k) for k in RUNTIME_PACKAGES},
        device="cpu",
        dtype="float32",
    )
    for key, name in [
        ("weights", "weights.safetensors"),
        ("labels", "labels.json"),
        ("architecture", "config.json"),
    ]:
        m[key] = {"path": name, "sha256": file_hash(root / name)}
    path = root / "manifest.json"
    path.write_text(json.dumps(m))
    return path, m, config, labels


def png(size=(37, 21), mode="RGB", color="red"):
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
def local_model(tmp_path):
    path, m, config, labels = tiny_bundle(tmp_path / "model")
    c = build(Settings(data_dir=tmp_path / "data"), initialize=True)
    reg = c.taggers.register(path)
    with c.store.read() as tx:
        manifest = c.taggers.manifest(tx, reg["fingerprint"])
    yield c, reg, manifest, path, config, labels
    c.store.engine.dispose()


def test_real_architecture_full_output_single_sigmoid_and_rope(local_model):
    import torch

    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger

    c, reg, m, *_ = local_model
    tagger = PixaiTagger(m)
    scores = tagger.predict(png())
    assert len(scores) == 3
    for precision in ("half", "bfloat16"):
        model = copy.deepcopy(tagger.model)
        before = {n: b.clone() for n, b in model.named_buffers() if b.is_complex()}
        assert before
        getattr(model, precision)()
        after = dict(model.named_buffers())
        assert all(torch.equal(b, after[n]) and after[n].is_complex() for n, b in before.items())
    artifact = c.taggers.prepare_output(
        {"asset_id": "synthetic", "sha256": "a" * 64}, reg["fingerprint"], m, scores
    )
    assert c.taggers.output(artifact)["scores"] == pytest.approx(torch.tensor(scores).sigmoid().tolist())
    tagger.close()
    assert not hasattr(tagger, "model")


def test_registry_relocation_config_hash_and_declaration_identity(local_model, tmp_path):
    c, reg, m, path, *_ = local_model
    dest = tmp_path / "relocated"
    shutil.copytree(path.parent, dest)
    assert c.taggers.register(dest / "manifest.json") == reg
    (dest / "config.json").write_text("{}")
    with pytest.raises(PVIError) as exc:
        c.taggers.register(dest / "manifest.json")
    assert exc.value.code == "MODEL_MANIFEST_CHANGED"
    original = json.loads(path.read_text())
    original["dtype"] = "float16"
    with pytest.raises(ValueError):
        PixaiManifest.model_validate(original)
    original.update(device="cuda:0", cuda_capability=[12, 0])
    path.write_text(json.dumps(original))
    with pytest.raises(PVIError) as exc:
        c.taggers.register(path)
    assert exc.value.code == "MODEL_REVISION_CONFLICT"


@pytest.mark.parametrize(
    "key,value",
    [
        ("retain_cls_token", True),
        ("return_interm_layers", True),
        ("rel_pos_blocks", False),
        ("use_act_checkpoint", True),
        ("img_size", 1009),
        ("global_att_blocks", [99]),
        ("tags", ["wrong"]),
        ("tags_split", [["general", True]]),
    ],
)
def test_unsupported_architecture_is_rejected(local_model, key, value):
    from hashlib import sha256

    _, _, m, _, config, labels = local_model
    config[key] = value
    raw = json.dumps(config).encode()
    m = copy.deepcopy(m)
    m["architecture"]["sha256"] = sha256(raw).hexdigest()
    with pytest.raises(PVIError):
        read_architecture(raw, m, labels)


def test_preprocess_alpha_padding_and_extreme_aspect():
    torch = pytest.importorskip("torch")
    pytest.importorskip("timm")
    from pvi_core.vision.adapters.pixai_tagger import preprocess_image

    x = preprocess_image(png((8, 4), "RGBA", (255, 0, 0, 0)), 56)
    assert x.shape == (1, 3, 56, 56)
    assert torch.all(x[:, :, 14:42, :] == 1) and torch.all(x[:, :, :14, :] == -1)
    with pytest.raises(PVIError) as exc:
        preprocess_image(png((10000, 1)), 56)
    assert exc.value.code == "PREDICTION_INPUT_UNSUPPORTED"


def test_runtime_and_weights_rejected_without_partial_output(local_model, monkeypatch):
    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger

    c, _, m, *_ = local_model
    bad = copy.deepcopy(m)
    bad["runtime_versions"]["torch"] = "wrong"
    with pytest.raises(PVIError) as exc:
        PixaiTagger(bad)
    assert exc.value.code == "MODEL_RUNTIME_MISMATCH"
    from pathlib import Path

    Path(m["weights"]["path"]).write_bytes(b"not a pickle and never executed")
    with pytest.raises(PVIError) as exc:
        PixaiTagger(m)
    assert exc.value.code == "MODEL_MANIFEST_CHANGED"
    assert not (c.settings.data_dir / "tag-predictions").exists()


def test_pixai_production_dispatch_workflow_retry_and_cleanup(tmp_path, monkeypatch):
    import errno

    from fastapi.testclient import TestClient
    from test_annotations_api import post

    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger
    from services.api.app import create_app
    from services.worker.main import run_worker

    path, m, _, _ = tiny_bundle(tmp_path / "model")
    source = tmp_path / "images"
    source.mkdir()
    (source / "one.png").write_bytes(png())
    c = build(
        Settings(data_dir=tmp_path / "data", modules={"taxonomy": True, "vision_tagger": True}),
        initialize=True,
    )
    try:
        with c.store.write() as tx:
            lib = c.assets.register(tx, str(source), "synthetic")
            c.workflows.queue(tx, lib["library_id"])
        run_worker(c, once=True)
        reg = c.taggers.register(path)
        vp = tmp_path / "vocabulary.json"
        vp.write_text(
            json.dumps(
                dict(
                    format_version=1,
                    version="pixai-tiny-v1",
                    namespace="synthetic-pixai",
                    label_manifest_hash=m["labels"]["sha256"],
                    mappings={},
                )
            )
        )
        c.tags.register_vocabulary(vp)
        closed = []
        close = PixaiTagger.close

        def track(self):
            close(self)
            closed.append(True)

        monkeypatch.setattr(PixaiTagger, "close", track)
        with TestClient(create_app(c, "test-session")) as api:
            api.headers.update({"Authorization": "Bearer test-session"})
            profile = post(
                api,
                "/api/tags/prediction-profiles",
                dict(
                    tagger_fingerprint=reg["fingerprint"],
                    vocabulary_pack_version="pixai-tiny-v1",
                    policy=dict(
                        thresholds={"general": 0.5, "rating": 0.5},
                        enabled_categories=["general"],
                        mutual_exclusions=[],
                        margin=0,
                    ),
                ),
                status=201,
            )
            aid = api.get("/api/assets").json()["items"][0]["asset_id"]
            sel = api.post(
                "/api/tags/predictions/preview-selection",
                json=dict(profile_id=profile["profile_id"], asset_ids=[aid], include_hidden=False),
            ).json()
            run = post(
                api,
                "/api/tags/prediction-runs",
                dict(
                    selection_id=sel["selection_id"],
                    profile_id=profile["profile_id"],
                    expected_catalog_revision=sel["catalog_revision"],
                ),
                status=202,
            )
            save = c.taggers.prepare_output

            def full(*args):
                raise OSError(errno.ENOSPC, "synthetic disk full")

            monkeypatch.setattr(c.taggers, "prepare_output", full)
            run_worker(c, once=True)
            assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "FAILED"
            assert closed == [True]
            monkeypatch.setattr(c.taggers, "prepare_output", save)
            post(api, "/api/jobs/" + run["job_id"] + "/retry", {}, status=202)
            run_worker(c, once=True)
            result = api.get("/api/tags/prediction-runs/" + run["run_id"]).json()
            assert result["state"] == "SUCCEEDED" and not result["search_updated"]
            assert (
                len(api.get(f"/api/assets/{aid}/tags?profile_id={profile['profile_id']}").json()["predicted"])
                == 3
            )
            assert closed == [True, True]
        with c.store.read() as tx:
            assert c.retrieval_plans.repo.rows(tx, "consumptions") == []
        assert (source / "one.png").read_bytes() == png()
    finally:
        c.store.engine.dispose()


@pytest.mark.parametrize("failure", ["container", "shape", "oom"])
def test_constructor_failures_are_controlled_and_release(local_model, monkeypatch, failure):
    from pathlib import Path

    import torch
    from safetensors.torch import save_file

    from pvi_core.vision.adapters.pixai_architecture import ViTDetCls
    from pvi_core.vision.adapters.pixai_tagger import PixaiTagger

    _, _, m, *_ = local_model
    m = copy.deepcopy(m)
    if failure == "container":
        Path(m["weights"]["path"]).write_bytes(b"broken")
    elif failure == "shape":
        save_file({"head.weight": torch.ones(1)}, m["weights"]["path"])
    else:

        def oom(self, *a, **k):
            raise torch.cuda.OutOfMemoryError("synthetic injected OOM")

        monkeypatch.setattr(ViTDetCls, "to", oom)
    m["weights"]["sha256"] = file_hash(Path(m["weights"]["path"]))
    closed = []
    close = PixaiTagger.close

    def track(self):
        close(self)
        closed.append(True)

    monkeypatch.setattr(PixaiTagger, "close", track)
    with pytest.raises(PVIError) as exc:
        PixaiTagger(m)
    assert exc.value.code == (
        "PREDICTOR_RESOURCE_EXHAUSTED" if failure == "oom" else "MODEL_MANIFEST_CHANGED"
    )
    assert closed == [True]
