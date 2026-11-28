# ruff: noqa: F811
import hashlib
from itertools import product
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_collections_hybrid import create_album
from test_tag_projection import projected  # noqa: F401
from test_visual_search import TestEncoder

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.adapters.database import Database
from pvi_core.platform.config import Settings
from services.api.app import create_app
from services.worker.main import run_worker

COMBINATIONS = [v for v in product([False, True], repeat=4) if not v[1] or v[0]]


@pytest.mark.parametrize("taxonomy,tagger,vision,collections", COMBINATIONS)
def test_restart_module_matrix_retains_data_and_fails_closed(
    projected, tmp_path, taxonomy, tagger, vision, collections
):
    import numpy as np

    case, _ = projected
    c, api, _, aid, source, *_ = case
    album, _ = create_album(case)
    encoder = TestEncoder(tmp_path / "encoder")
    c.search.enabled = True
    c.search.factory = lambda _: encoder
    with c.store.read() as tx:
        rev = c.store.revision(tx)
    prepared = c.search.prepare_generation(encoder, [aid], np.array([[1, 0, 0]], dtype=np.float32), rev)
    with c.store.write() as tx:
        identity = c.search.commit_generation(tx, prepared)
    c.search.activate(identity, 0)
    before = hashlib.sha256((source / "one.png").read_bytes()).hexdigest()
    restarted = build(
        Settings(
            data_dir=c.settings.data_dir,
            modules={
                "taxonomy": taxonomy,
                "vision_tagger": tagger,
                "vision": vision,
                "collections": collections,
            },
            encoder={"weights_path": str(tmp_path / "encoder"), "experimental": True},
        ),
        encoder_factory=TestEncoder,
    )
    with TestClient(create_app(restarted, "matrix")) as client:
        client.headers.update({"Authorization": "Bearer matrix"})
        assert client.get("/api/assets").status_code == 200
        assert client.post("/api/search/hybrid", json={"text": "synthetic"}).status_code == (
            200 if vision else 503
        )
        assert client.post(
            "/api/search/tags",
            json={"tag_query": "canonical:test_shape", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
        ).status_code == (200 if taxonomy else 503)
        assert client.post(
            "/api/search/hybrid",
            json={"text": "synthetic", "filter_query": "canonical:test_shape", "query_schema_version": 2},
        ).status_code == (200 if vision and taxonomy else 503)
        path = f"/api/albums/{album['album_id']}"
        assert client.get(path).status_code == (200 if collections else 503)
        assert client.get(path + "/items").status_code == (200 if collections and taxonomy else 503)
        if collections:
            post(client, path + "/update", {"expected_revision": 1, "name": "metadata-only"})
        with restarted.store.read() as tx:
            assert restarted.retrieval_plans.repo.rows(tx, "consumptions") == []
            assert len(restarted.taggers.predictions_for(tx, case[2]["fingerprint"])) == 1
    assert hashlib.sha256((source / "one.png").read_bytes()).hexdigest() == before
    restarted.store.engine.dispose()


@pytest.mark.parametrize("version", ["0010_auto_tags", "0011_tag_projections"])
def test_legacy_backup_upgrade_and_restore_original_version(tmp_path, version):
    from alembic import command
    from alembic.config import Config

    store = Database(tmp_path / "old")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, version)
        conn.execute(text("INSERT INTO app_state(name,value) VALUES('local_user_id','compatibility-user')"))
        conn.execute(
            text(
                "INSERT INTO operation_receipts(method,path,key,request_hash,http_status,result_json,created_at) VALUES('POST','/api/tags/concepts','legacy-receipt','hash',201,'{}','before')"
            )
        )
    for name in ("runtime", "thumbnails", "staging", "config"):
        (tmp_path / "old" / name).mkdir(exist_ok=True)
    operations = maintenance()
    operations.backup(store, tmp_path / "old", tmp_path / "before-backup")
    store.check_schema(allow_old=True)
    store.initialize()
    assert store.schema_version() == "0034_source_input_artifact"
    with store.read() as tx:
        assert store.local_user(tx) == "compatibility-user"
        assert tx.connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
    assert store.resolve("POST", "/api/tags/concepts", "legacy-receipt")["state"] == "FOUND"
    operations.restore(tmp_path / "before-backup", tmp_path / "rollback-copy")
    rollback = Database(tmp_path / "rollback-copy")
    assert rollback.schema_version() == version
    rollback.check_schema(allow_old=True)
    rollback.initialize()
    assert rollback.resolve("POST", "/api/tags/concepts", "legacy-receipt")["state"] == "FOUND"
    rollback.engine.dispose()
    store.engine.dispose()


def test_backup_correction_history_and_restore_never_resurrect_suppression(projected, tmp_path):
    case, concept = projected
    c, api, _, aid, *_ = case
    album, _ = create_album(case)
    saved = post(
        api,
        "/api/tags/corrections",
        {
            "asset_id": aid,
            "target_key": {"concept_id": concept["concept_id"]},
            "action": "SUPPRESS_PREDICTION",
            "expected_target_revision": 0,
        },
        "acceptance-suppress",
    )
    run_worker(c, once=True)
    operations = maintenance()
    operations.backup(c.store, c.settings.data_dir, tmp_path / "backup")
    operations.restore(tmp_path / "backup", tmp_path / "restore")
    restored = build(Settings(data_dir=tmp_path / "restore", modules={"taxonomy": True, "collections": True}))
    assert restored.albums.items(album["album_id"])["count"] == 0
    with restored.store.read() as tx:
        history = restored.tag_governance.history(tx, aid)
        assert history[-1]["event_id"] == saved["event_id"]
    assert (
        restored.store.resolve("POST", "/api/tags/corrections", "acceptance-suppress")["result"]["event_id"]
        == saved["event_id"]
    )
    restored.store.engine.dispose()


@pytest.mark.parametrize(
    "damage", ["missing_file", "bad_manifest", "bad_schema_shape", "wrong_schema", "bad_database"]
)
def test_restore_rejects_damaged_backup_before_touching_target(projected, tmp_path, damage):
    import json

    from pvi_core.kernel.types import PVIError

    c, *_ = projected[0]
    operations = maintenance()
    backup = tmp_path / "damaged"
    operations.backup(c.store, c.settings.data_dir, backup)
    manifest_path = backup / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if damage == "missing_file":
        (backup / "pvi.sqlite3").unlink()
    elif damage == "bad_manifest":
        manifest_path.write_text("[]")
    elif damage == "bad_schema_shape":
        manifest["schema"] = []
        manifest_path.write_text(json.dumps(manifest))
    elif damage == "wrong_schema":
        manifest["schema"] = "0011_tag_projections"
        manifest_path.write_text(json.dumps(manifest))
    else:
        (backup / "pvi.sqlite3").write_bytes(b"not a sqlite database")
        manifest["files"]["pvi.sqlite3"] = hashlib.sha256((backup / "pvi.sqlite3").read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(PVIError) as caught:
        operations.restore(backup, tmp_path / "untouched-target")
    assert caught.value.code in {"BACKUP_CORRUPT", "BACKUP_INCOMPATIBLE"}
    assert not (tmp_path / "untouched-target").exists()


def test_identical_content_reuses_output_but_modified_variant_reinfers(tagged):
    from PIL import Image
    from test_auto_tags import queue

    from scripts.synthetic_tagger import SyntheticTagger

    c, api, profile, aid, source, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    original = (source / "one.png").read_bytes()
    (source / "copy.png").write_bytes(original)
    with Image.open(source / "one.png") as image:
        changed = image.convert("RGB")
        changed.putpixel((0, 0), (255, 0, 0))
        changed.save(source / "variant.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    run_worker(c, once=True)
    assets = api.get("/api/assets").json()["items"]
    assert len(assets) == 2
    assert len(api.get(f"/api/assets/{aid}").json()["files"]) == 2
    calls = []

    class CountingTagger(SyntheticTagger):
        def predict(self, raw):
            calls.append(hashlib.sha256(raw).hexdigest())
            return super().predict(raw)

    c.tagging.factory = CountingTagger
    selection = api.post(
        "/api/tags/predictions/preview-selection",
        json={"profile_id": profile["profile_id"], "library_scope": {"mode": "ALL_ENABLED", "ids": []}},
    ).json()
    post(
        api,
        "/api/tags/prediction-runs",
        {
            "profile_id": profile["profile_id"],
            "selection_id": selection["selection_id"],
            "expected_catalog_revision": selection["catalog_revision"],
        },
        status=202,
    )
    run_worker(c, once=True)
    assert calls == [hashlib.sha256((source / "variant.png").read_bytes()).hexdigest()]
    assert (source / "one.png").read_bytes() == original


def test_cache_gc_preserves_prediction_and_original_artifacts(projected):
    c, _, _, _, source, *_ = projected[0]
    paths = list((c.settings.data_dir / "tag-predictions").rglob("*.json")) + list(source.glob("*"))
    hashes = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}
    assert hashes
    maintenance().gc_thumbnails(c.store, c.settings.data_dir, True)
    assert all(
        p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == digest for p, digest in hashes.items()
    )


def test_restore_copy_failure_is_explicit_and_source_unchanged(projected, tmp_path, monkeypatch):
    from pvi_core.kernel.types import PVIError

    c, *_ = projected[0]
    operations = maintenance()
    backup = tmp_path / "backup-copy-fault"
    operations.backup(c.store, c.settings.data_dir, backup)
    original = hashlib.sha256(c.store.path.read_bytes()).hexdigest()

    def full(*args, **kwargs):
        raise OSError("synthetic disk full")

    monkeypatch.setattr(operations.shutil, "copy2", full)
    with pytest.raises(PVIError) as caught:
        operations.restore(backup, tmp_path / "partial-target")
    assert caught.value.code == "RESTORE_INCOMPLETE"
    assert hashlib.sha256(c.store.path.read_bytes()).hexdigest() == original
    assert (backup / "manifest.json").exists()


def test_g04_distinct_concepts_and_g06_prediction_identity(projected):
    from test_auto_tags import selection

    case, _ = projected
    c, api, profile, aid, *_ = case
    solo = post(
        api, "/api/tags/concepts", {"canonical_name": "solo", "slug": "solo", "type": "general"}, status=201
    )
    post(
        api,
        "/api/tags/concepts",
        {"canonical_name": "1girl", "slug": "one_girl", "type": "general"},
        status=201,
    )
    character = post(
        api,
        "/api/tags/concepts",
        {"canonical_name": "synthetic character", "slug": "synthetic_character", "type": "character"},
        status=201,
    )
    post(
        api,
        "/api/tags/corrections",
        {
            "asset_id": aid,
            "target_key": {"concept_id": solo["concept_id"]},
            "action": "ADD_CONFIRMED",
            "expected_target_revision": 0,
        },
    )
    for _ in range(5):
        run_worker(c, once=True)
    model = api.get("/api/tags/predictors").json()["items"][0]
    post(
        api,
        "/api/tags/vocabularies",
        {
            "version": "synthetic-character",
            "namespace": "synthetic",
            "label_manifest_hash": model["label_manifest_hash"],
            "mappings": {"1": character["concept_id"]},
        },
        status=201,
    )
    draft = post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": profile["fingerprint"],
            "vocabulary_pack_version": "synthetic-character",
            "policy": profile["policy"],
        },
        status=201,
    )
    preview = selection((c, api, draft, *case[3:]))
    state = api.get("/api/tags/projection-state").json()
    post(
        api,
        f"/api/tags/prediction-profiles/{draft['profile_id']}/activate",
        {
            "selection_id": preview["selection_id"],
            "expected_activation_revision": state["activation_revision"],
        },
        status=202,
    )
    run_worker(c, once=True)

    def query(q, scope):
        r = api.post(
            "/api/search/tags", json={"tag_query": q, "query_schema_version": 2, "label_scope": scope}
        )
        assert r.status_code == 200, r.text
        return r.json()

    assert query("tag:solo", "CONFIRMED")["count"] == 1
    assert query("tag:1girl", "CONFIRMED")["count"] == 0
    hit = query("character:synthetic_character", "EFFECTIVE")["results"][0]
    assert hit["matched_evidence"][0]["origin"] == "MODEL"
    assert query("character:synthetic_character", "CONFIRMED")["count"] == 0
    assert (
        api.post(
            "/api/search/tags",
            json={
                "tag_query": "tag_source:pixiv AND character:synthetic_character",
                "query_schema_version": 2,
            },
        ).status_code
        == 503
    )


@pytest.mark.parametrize("version", ["0010_auto_tags", "0011_tag_projections"])
def test_cli_backup_then_migrate_old_database_without_loading_sealed_config(tmp_path, version):
    import json

    from alembic import command
    from alembic.config import Config
    from typer.testing import CliRunner

    from services.cli.main import app

    store = Database(tmp_path / "legacy-cli")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, version)
    for directory in ("runtime", "config", "thumbnails"):
        (tmp_path / "legacy-cli" / directory).mkdir(exist_ok=True)
    (tmp_path / "legacy-cli" / "config" / "retrieval-sources.json").write_text("invalid synthetic sentinel")
    config = tmp_path / "maintenance.toml"
    config.write_text("config_version=1\ndata_dir=" + json.dumps((tmp_path / "legacy-cli").as_posix()) + "\n")
    runner = CliRunner()
    result = runner.invoke(app, ["backup", "--output", str(tmp_path / "cli-backup"), "--config", str(config)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads((tmp_path / "cli-backup" / "manifest.json").read_text())["schema"] == version
    result = runner.invoke(app, ["migrate", "--config", str(config)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert store.schema_version() == "0034_source_input_artifact"
    store.engine.dispose()
