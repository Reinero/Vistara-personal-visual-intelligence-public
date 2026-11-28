import hashlib
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_annotations_api import post

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.config import Settings
from scripts.synthetic_tagger import SyntheticTagger, register_synthetic_tagger
from services.api.app import create_app
from services.worker.main import run_worker


@pytest.fixture
def tagged(tmp_path):
    source = tmp_path / "images"
    source.mkdir()
    Image.new("RGB", (30, 40), "blue").save(source / "one.png")
    c = build(
        Settings(data_dir=tmp_path / "data", modules={"taxonomy": True, "vision_tagger": True}),
        initialize=True,
        tagger_factory=SyntheticTagger,
    )
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(source), "synthetic")
        c.workflows.queue(tx, lib["library_id"])
    run_worker(c, once=True)
    model, path, vp = register_synthetic_tagger(c, tmp_path)
    with TestClient(create_app(c, "test-session")) as api:
        api.headers.update({"Authorization": "Bearer test-session"})
        profile = post(
            api,
            "/api/tags/prediction-profiles",
            {
                "tagger_fingerprint": model["fingerprint"],
                "vocabulary_pack_version": "synthetic-v1",
                "policy": {
                    "thresholds": {"general": 0.5},
                    "enabled_categories": ["general"],
                    "mutual_exclusions": [],
                    "margin": 0,
                },
            },
            status=201,
        )
        aid = api.get("/api/assets").json()["items"][0]["asset_id"]
        yield c, api, profile, aid, source, path
    c.store.engine.dispose()


def selection(case, predict=True):
    _, api, p, aid, *_ = case
    r = api.post(
        "/api/tags/predictions/preview-selection",
        json={
            "profile_id": p["profile_id"] if predict else None,
            "asset_ids": [aid],
            "include_hidden": False,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def queue(case, predict=True, key=None):
    _, api, p, *_ = case
    s = selection(case, predict)
    body = (
        {
            "selection_id": s["selection_id"],
            "profile_id": p["profile_id"],
            "expected_catalog_revision": s["catalog_revision"],
        }
        if predict
        else {"selection_id": s["selection_id"], "formats": ["XMP", "IPTC"]}
    )
    return post(
        api, "/api/tags/prediction-runs" if predict else "/api/tags/legacy-import-runs", body, key, 202
    ), body


def test_complete_prediction_and_expired_preview_receipt(tagged):
    c, api, p, aid, source, _ = tagged
    original = hashlib.sha256((source / "one.png").read_bytes()).hexdigest()
    run, body = queue(tagged, key="run-once")
    run_worker(c, once=True)
    result = api.get("/api/tags/prediction-runs/" + run["run_id"]).json()
    assert result["state"] == "SUCCEEDED" and result["search_updated"] is False
    tags = api.get(f"/api/assets/{aid}/tags?profile_id={p['profile_id']}").json()
    assert [r["score"] for r in tags["predicted"]] == [0.2, 0.9]
    assert tags["confirmed"] == [] and tags["coverage"] == "READY"
    # Preview storage disappears on restart; receipt must win before preview validation.
    c.tagging.secret = b"changed"
    assert post(api, "/api/tags/prediction-runs", body, "run-once", 202)["run_id"] == run["run_id"]
    assert hashlib.sha256((source / "one.png").read_bytes()).hexdigest() == original
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []


def test_readonly_legacy_import_dedup_and_revised_sidecar(tagged):
    c, api, _, aid, source, _ = tagged
    side = source / "one.xmp"

    def write(tag):
        side.write_text(
            f'<x xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><dc:subject><rdf:Bag><rdf:li>{tag}</rdf:li></rdf:Bag></dc:subject></x>',
            encoding="utf-8",
        )

    write("old_tag")
    raw = side.read_bytes()
    run, _ = queue(tagged, False)
    run_worker(c, once=True)
    assert side.read_bytes() == raw
    rows = api.get(f"/api/assets/{aid}/tags").json()["legacy_observations"]
    assert len(rows) == 1 and rows[0]["review_status"] == "UNREVIEWED" and rows[0]["source_unknown"] == 1
    queue(tagged, False)
    run_worker(c, once=True)
    assert len(api.get(f"/api/assets/{aid}/tags").json()["legacy_observations"]) == 1
    write("changed_tag")
    queue(tagged, False)
    run_worker(c, once=True)
    assert len(api.get(f"/api/assets/{aid}/tags").json()["legacy_observations"]) == 2


@pytest.mark.parametrize(
    "mode,code",
    [("xml", "UNSAFE_METADATA"), ("ambiguous", "AMBIGUOUS_SIDECAR"), ("huge", "METADATA_TOO_LARGE")],
)
def test_metadata_failures_are_not_empty_success(tagged, mode, code):
    c, api, _, aid, source, _ = tagged
    (source / "one.xmp").write_bytes(
        b'<!DOCTYPE x [<!ENTITY a SYSTEM "file:///private">]><x/>'
        if mode == "xml"
        else b"x" * (1024 * 1024 + 1)
        if mode == "huge"
        else b"<x/>"
    )
    if mode == "ambiguous":
        Image.new("RGB", (10, 10)).save(source / "one.jpg")
    run, _ = queue(tagged, False)
    run_worker(c, once=True)
    report = api.get("/api/tags/prediction-runs/" + run["run_id"]).json()
    assert report["state"] == "FAILED"
    items = api.get("/api/tags/prediction-runs/" + run["run_id"] + "/items").json()["items"]
    assert items[0]["error_code"] == code
    assert api.get(f"/api/assets/{aid}/tags").json()["legacy_observations"] == []


def test_cancel_retry_preserves_inputs_and_reuses_cache(tagged):
    c, api, p, aid, _, _ = tagged
    run, _ = queue(tagged)
    post(api, f"/api/jobs/{run['job_id']}/cancel", {})
    retried = post(api, f"/api/jobs/{run['job_id']}/retry", {}, status=202)
    assert retried["job_id"] != run["job_id"]
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"
    assert api.get(f"/api/assets/{aid}/tags?profile_id={p['profile_id']}").json()["coverage"] == "READY"


@pytest.mark.parametrize("damage", ["weights", "labels", "nan"])
def test_invalid_model_or_output_is_failed_not_ready(tagged, damage):
    c, api, p, aid, _, path = tagged
    if damage == "nan":
        c.tagging.factory = lambda m: type("Bad", (), {"predict": lambda self, raw: [float("nan"), 0.2]})()
    else:
        (path.parent / ("model.onnx" if damage == "weights" else "labels.json")).write_bytes(b"changed")
    run, _ = queue(tagged)
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "FAILED"
    assert api.get(f"/api/assets/{aid}/tags?profile_id={p['profile_id']}").json()["coverage"] == "FAILED"


def test_backup_restore_saved_predictions_without_model(tagged, tmp_path):
    c, api, p, aid, _, path = tagged
    queue(tagged)
    run_worker(c, once=True)
    (c.settings.data_dir / "tag-predictions" / "interrupted.tmp").write_bytes(b"incomplete")
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    (path.parent / "model.onnx").unlink()
    other = build(c.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    with other.store.read() as tx:
        result = other.tagging.asset_tags(tx, aid, p["profile_id"], None, 20)
        assert len(result["predicted"]) == 2 and result["coverage"] == "READY"
    other.store.engine.dispose()


def test_preview_stale_and_taxonomy_receipt_isolation(tagged):
    c, api, _, _, _, _ = tagged
    s = selection(tagged)
    with c.store.write() as tx:
        c.store.bump(tx)
    post(
        api,
        "/api/tags/prediction-runs",
        {
            "selection_id": s["selection_id"],
            "profile_id": tagged[2]["profile_id"],
            "expected_catalog_revision": s["catalog_revision"],
        },
        status=409,
    )
    run, body = queue(tagged, key="isolation")
    c.tags.enabled = False
    assert (
        api.post(
            "/api/operations/resolve",
            json={"method": "POST", "path": "/api/tags/prediction-runs", "idempotency_key": "isolation"},
        ).status_code
        == 503
    )
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).status_code == 503


def test_real_onnx_adapter_on_synthetic_graph(tagged):
    pytest.importorskip("onnxruntime")
    from importlib.metadata import version

    import onnx
    from onnx import TensorProto, helper

    c, api, _, aid, _, path = tagged
    tensor = helper.make_tensor("scores", TensorProto.FLOAT, [1, 2], [0.2, 0.9])
    node = helper.make_node("Constant", [], ["output"], value=tensor)
    graph = helper.make_graph(
        [node],
        "synthetic",
        [helper.make_tensor_value_info("input", TensorProto.FLOAT, [1, 448, 448, 3])],
        [helper.make_tensor_value_info("output", TensorProto.FLOAT, [1, 2])],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    model.ir_version = 8
    weights = path.parent / "constant.onnx"
    onnx.save(model, weights)
    data = json.loads(path.read_text())
    data["revision"] = "real-synthetic-onnx"
    data["weights"] = {"path": weights.name, "sha256": hashlib.sha256(weights.read_bytes()).hexdigest()}
    data["runtime_versions"] = {name: version(name) for name in ("onnxruntime", "numpy", "Pillow")}
    path.write_text(json.dumps(data))
    registered = c.taggers.register(path)
    from pvi_core.vision.adapters.onnx_tagger import OnnxTagger

    c.tagging.factory = OnnxTagger
    profile = post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": registered["fingerprint"],
            "vocabulary_pack_version": "synthetic-v1",
            "policy": {
                "thresholds": {"general": 0.5},
                "enabled_categories": ["general"],
                "mutual_exclusions": [],
                "margin": 0,
            },
        },
        status=201,
    )
    case = (c, api, profile, aid, *tagged[4:])
    run, _ = queue(case)
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"
    tags = api.get(f"/api/assets/{aid}/tags?profile_id={profile['profile_id']}").json()
    assert [r["score"] for r in tags["predicted"]] == pytest.approx([0.2, 0.9])


def test_disk_full_recovery_and_preview_tampering(tagged, monkeypatch):
    import errno

    c, api, p, aid, *_ = tagged
    s = selection(tagged)
    post(
        api,
        "/api/tags/prediction-runs",
        {
            "selection_id": s["selection_id"] + "x",
            "profile_id": p["profile_id"],
            "expected_catalog_revision": s["catalog_revision"],
        },
        status=409,
    )
    original = c.taggers.prepare_output

    def fail(*args):
        raise OSError(errno.ENOSPC, "synthetic disk full")

    monkeypatch.setattr(c.taggers, "prepare_output", fail)
    run, _ = queue(tagged)
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "FAILED"
    assert api.get(f"/api/assets/{aid}/tags?profile_id={p['profile_id']}").json()["predicted"] == []
    monkeypatch.setattr(c.taggers, "prepare_output", original)
    post(api, f"/api/jobs/{run['job_id']}/retry", {}, status=202)
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"


def test_process_crash_rolls_back_result_and_resumes(tagged, tmp_path):
    import subprocess
    import sys
    import time

    from sqlalchemy import text

    c, api, _, _, _, _ = tagged
    run, _ = queue(tagged)
    code = """
import os,sys
from pathlib import Path
from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from scripts.synthetic_tagger import SyntheticTagger
from services.worker.main import run_worker
c=build(Settings(data_dir=Path(sys.argv[1]),modules={'taxonomy':True,'vision_tagger':True}),tagger_factory=SyntheticTagger)
original=c.taggers.save
def crash(*args):
 original(*args)
 os._exit(27)
c.taggers.save=crash
run_worker(c,once=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(c.settings.data_dir)],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=30,
    )
    assert result.returncode == 27
    with c.store.write() as tx:
        assert c.taggers.repo.rows(tx, "tag_prediction_artifacts") == []
        tx.connection.execute(
            text("UPDATE jobs SET lease_until=:t WHERE job_id=:j"), {"t": time.time() - 1, "j": run["job_id"]}
        )
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"


@pytest.mark.parametrize(
    "policy",
    [{}, {"thresholds": {"general": 0.5}, "enabled_categories": [{}], "mutual_exclusions": [], "margin": 0}],
)
def test_invalid_policy_is_422_without_profile_write(tagged, policy):
    c, api, p, *_ = tagged
    post(
        api,
        "/api/tags/prediction-profiles",
        {"tagger_fingerprint": p["fingerprint"], "vocabulary_pack_version": "synthetic-v1", "policy": policy},
        status=422,
    )
    with c.store.read() as tx:
        assert len(c.tags.profiles(tx)) == 1


def test_disabled_tagger_keeps_saved_output_and_blocks_new_prediction(tagged):
    c, api, p, aid, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    c.tagging.enabled = False
    assert len(api.get(f"/api/assets/{aid}/tags?profile_id={p['profile_id']}").json()["predicted"]) == 2
    assert (
        api.post(
            "/api/tags/predictions/preview-selection",
            json={"profile_id": p["profile_id"], "asset_ids": [aid]},
        ).status_code
        == 503
    )
    assert api.post("/api/tags/predictions/preview-selection", json={"asset_ids": [aid]}).status_code == 200


def test_migration_from_schema9_preserves_old_facts(tmp_path):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from pvi_core.platform.adapters.database import Database

    store = Database(tmp_path / "old")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0009_sealed_execution")
        conn.exec_driver_sql("INSERT INTO app_state(name,value) VALUES('private-marker','unchanged')")
    store.initialize()
    with store.read() as tx:
        assert (
            tx.connection.exec_driver_sql("SELECT value FROM app_state WHERE name='private-marker'").scalar()
            == "unchanged"
        )
        assert not tx.connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    store.engine.dispose()


def test_same_asset_scope_selects_only_its_requested_sidecar(tagged, tmp_path):
    import shutil

    c, api, _, aid, source, _ = tagged
    other = tmp_path / "other"
    other.mkdir()
    shutil.copy2(source / "one.png", other / "one.png")
    xml = '<x xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><dc:subject><rdf:Bag><rdf:li>{}</rdf:li></rdf:Bag></dc:subject></x>'
    (source / "one.xmp").write_text(xml.format("first"), encoding="utf-8")
    (other / "one.xmp").write_text(xml.format("second"), encoding="utf-8")
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(other), "other")
        c.workflows.queue(tx, lib["library_id"])
    run_worker(c, once=True)
    s = api.post(
        "/api/tags/predictions/preview-selection",
        json={"library_scope": {"mode": "FIXED_IDS", "ids": [lib["library_id"]]}},
    ).json()
    post(
        api,
        "/api/tags/legacy-import-runs",
        {"selection_id": s["selection_id"], "formats": ["XMP"]},
        status=202,
    )
    run_worker(c, once=True)
    assert [r["raw_tag"] for r in api.get(f"/api/assets/{aid}/tags").json()["legacy_observations"]] == [
        "second"
    ]


def test_two_tabs_share_one_frozen_prediction_run(tagged):
    from concurrent.futures import ThreadPoolExecutor

    c, api, p, _, _, _ = tagged
    s = selection(tagged)
    body = {
        "selection_id": s["selection_id"],
        "profile_id": p["profile_id"],
        "expected_catalog_revision": s["catalog_revision"],
    }

    def submit(key):
        return post(api, "/api/tags/prediction-runs", body, key, 202)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["tab-a", "tab-b"]))
    assert results[0]["run_id"] == results[1]["run_id"]
    with c.store.read() as tx:
        assert len(c.taggers.run_records(tx)) == 1


def test_partial_retry_keeps_successful_items_and_reports_stage_truthfully(tagged):
    c, api, p, aid, source, _ = tagged
    original = (source / "one.png").read_bytes()
    Image.new("RGB", (30, 30), "green").save(source / "two.png")
    with c.store.write() as tx:
        lib = c.assets.libraries(tx)[0]
        c.workflows.queue(tx, lib["library_id"], True)
    run_worker(c, once=True)
    (source / "one.png").write_bytes(b"corrupt after scan")
    s = api.post(
        "/api/tags/predictions/preview-selection",
        json={"profile_id": p["profile_id"], "library_scope": {"mode": "ALL_ENABLED", "ids": []}},
    ).json()
    run = post(
        api,
        "/api/tags/prediction-runs",
        {
            "selection_id": s["selection_id"],
            "profile_id": p["profile_id"],
            "expected_catalog_revision": s["catalog_revision"],
        },
        status=202,
    )
    run_worker(c, once=True)
    job = api.get("/api/jobs/" + run["job_id"]).json()
    assert job["state"] == "PARTIAL"
    assert job["stages"][1]["state"] == "PARTIAL" and job["stages"][2]["state"] == "SUCCEEDED"
    (source / "one.png").write_bytes(original)
    with c.store.write() as tx:
        c.workflows.queue(tx, lib["library_id"], True)
    run_worker(c, once=True)
    retried = post(api, "/api/jobs/" + run["job_id"] + "/retry", {}, status=202)
    with c.store.read() as tx:
        assert len(c.jobs.items(tx, retried["job_id"])["items"]) == 1
    run_worker(c, once=True)
    assert api.get("/api/jobs/" + retried["job_id"]).json()["state"] == "SUCCEEDED"
    assert (source / "one.png").read_bytes() == original


def test_registration_cli_is_idempotent_and_does_not_load_sealed_sources(tagged, tmp_path):
    from typer.testing import CliRunner

    from services.cli.main import app

    c, api, _, _, _, path = tagged
    config = tmp_path / "local.toml"
    config.write_text(
        "config_version=1\ndata_dir=" + json.dumps(c.settings.data_dir.as_posix()) + "\n", encoding="utf-8"
    )
    # This malformed sealed source must not be loaded by tag model maintenance.
    (c.settings.data_dir / "config" / "retrieval-sources.json").write_text("not json", encoding="utf-8")
    runner = CliRunner()
    for command, manifest in [
        ("register-model", path),
        ("register-vocabulary", path.parent / "vocabulary.json"),
    ]:
        result = runner.invoke(app, ["tags", command, "--manifest", str(manifest), "--config", str(config)])
        assert result.exit_code == 0, result.output
    assert len(api.get("/api/tags/predictors").json()["items"]) == 1


def test_new_threshold_profile_reuses_full_scores_without_inference(tagged):
    c, api, p, aid, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    revised = post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": p["fingerprint"],
            "vocabulary_pack_version": "synthetic-v1",
            "policy": {
                "thresholds": {"general": 0.1},
                "enabled_categories": ["general"],
                "mutual_exclusions": [],
                "margin": 0,
            },
        },
        status=201,
    )

    def forbidden(_):
        raise AssertionError("cached outputs must not reinfer")

    c.tagging.factory = forbidden
    run, _ = queue((c, api, revised, aid, *tagged[4:]))
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "SUCCEEDED"
    tags = api.get(f"/api/assets/{aid}/tags?profile_id={revised['profile_id']}").json()
    assert [x["score"] for x in tags["predicted"]] == [0.2, 0.9]
