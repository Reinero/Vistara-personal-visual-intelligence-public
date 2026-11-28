# ruff: noqa: F811
import hashlib
import json
import sqlite3
from contextlib import closing

import pytest
from execution_recipe_fixtures import legacy_schema, revert_fixture_prediction_table
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_auto_tags import queue, tagged  # noqa: F401
from test_model_input_provenance import evidence, identity

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.database import SCHEMA_HEAD, Database
from pvi_core.platform.adapters.maintenance import backup, restore
from services.worker.main import run_worker


def recipe(fingerprint, cpu):
    return {
        "version": 1,
        "fingerprint": fingerprint,
        "device": "cpu" if cpu else "cuda:0",
        "provider": "torch",
        "dtype": "float32" if cpu else "bfloat16",
        "placement": "CPU_ONLY" if cpu else "GPU_ONLY",
        "runtime_versions": {"torch": "test"},
        "adapter_revision": "test-v1",
        "runtime_parameters": {"threads": 4},
    }


def test_backed_up_released_database_migrates_without_rewriting_prediction_identity(tagged, tmp_path):
    c, api, profile, aid, *_ = tagged
    queue(tagged, key="legacy-run")
    run_worker(c, once=True)
    with c.store.read() as tx:
        asset = c.assets.detail(tx, aid)
        old = c.taggers.cached(tx, asset["sha256"], profile["fingerprint"])
    original = (c.settings.data_dir / old["output_ref"]).read_bytes()
    revert_fixture_prediction_table(c.store, legacy_schema(tmp_path))

    backup(c.store, c.settings.data_dir, tmp_path / "old-package")
    legacy_copy = tmp_path / "old-restored"
    restore(tmp_path / "old-package", legacy_copy)
    target = Database(legacy_copy)
    assert target.schema_version() == "0024_manual_albums"
    target.initialize()
    assert target.schema_version() == SCHEMA_HEAD
    with target.read() as tx:
        assert not tx.connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        assert tx.connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert (
            tx.connection.execute(text("SELECT prediction_id FROM tag_prediction_assignments")).scalar_one()
            == old["prediction_id"]
        )
    target.engine.dispose()
    migrated = build(c.settings.model_copy(update={"data_dir": legacy_copy}))
    try:
        with migrated.store.read() as tx:
            row = migrated.taggers.cached(tx, old["asset_sha256"], old["fingerprint"])
            assert row == old
            assert migrated.taggers.validated_output(tx, row, asset, old["fingerprint"])["scores"] == [
                0.2,
                0.9,
            ]
        assert (legacy_copy / old["output_ref"]).read_bytes() == original
    finally:
        migrated.store.engine.dispose()


def test_recipe_partitions_and_v6_restore_reject_tampering(tagged, tmp_path):
    c, asset, fp, manifest = identity(tagged)
    proof = evidence(asset, fp, manifest)
    legacy = c.taggers.prepare_output(asset, fp, manifest, [0.2, 0.9], proof)
    with c.store.write() as tx:
        c.taggers.save(tx, legacy)
        ids = [c.taggers.register_execution_recipe(tx, recipe(fp, cpu), fp) for cpu in (False, True)]
    assert ids[0] != ids[1]
    for ri in ids:
        row = c.taggers.prepare_output(asset, fp, manifest, [0.1, 0.8], proof, execution_recipe_id=ri)
        other = c.taggers.prepare_output(asset, fp, manifest, [0.3, 0.7], proof, execution_recipe_id=ri)
        with c.store.write() as tx:
            assert c.taggers.save(tx, row) == row
            assert c.taggers.save(tx, other)["prediction_id"] == row["prediction_id"]
            assert c.taggers.validated_output(tx, row, asset, fp)["execution_recipe_id"] == ri
        with pytest.raises(IntegrityError), c.store.write() as tx:
            # A different prediction ID must not bypass the recipe cache key.
            c.taggers.repo.insert(tx, "tag_prediction_artifacts", other)
    with c.store.read() as tx:
        assert c.taggers.cached(tx, asset["sha256"], fp)["prediction_id"] == legacy["prediction_id"]
        assert len({c.taggers.cached(tx, asset["sha256"], fp, ri)["prediction_id"] for ri in ids}) == 2
        assert [x["prediction_id"] for x in c.taggers.predictions_for(tx, fp)] == [legacy["prediction_id"]]

    package = tmp_path / "v6"
    backup(c.store, c.settings.data_dir, package)
    manifest_path = package / "manifest.json"
    value = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert value["format_version"] == 6
    restore(package, tmp_path / "copy")
    with closing(sqlite3.connect(tmp_path / "copy/db/pvi.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM tag_prediction_artifacts").fetchone() == (3,)
    disguised = value | {"format_version": 1, "schema": SCHEMA_HEAD}
    manifest_path.write_text(json.dumps(disguised), encoding="utf-8")
    with pytest.raises(PVIError) as error:
        restore(package, tmp_path / "old-reader")
    assert error.value.code == "BACKUP_INCOMPATIBLE"
    assert not (tmp_path / "old-reader").exists()

    with closing(sqlite3.connect(package / "pvi.sqlite3")) as db, db:
        db.execute("UPDATE tag_execution_recipes SET recipe_json='{}' WHERE execution_recipe_id=?", (ids[0],))
    value["files"]["pvi.sqlite3"] = hashlib.sha256((package / "pvi.sqlite3").read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(PVIError) as error:
        restore(package, tmp_path / "corrupt")
    assert error.value.code == "BACKUP_CORRUPT"
    assert not (tmp_path / "corrupt").exists()


def test_failed_foreign_key_validation_rolls_back_table_and_revision(tagged, tmp_path):
    c, *_ = tagged
    queue(tagged, key="migration-rollback")
    run_worker(c, once=True)
    ddl = legacy_schema(tmp_path)
    revert_fixture_prediction_table(c.store, ddl)
    with closing(sqlite3.connect(c.store.path)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("UPDATE tag_prediction_assignments SET prediction_id='missing'")

    with pytest.raises(PVIError) as failure:
        c.store.initialize()
    assert failure.value.code == "MIGRATION_FOREIGN_KEY_INVALID"
    assert c.store.schema_version() == "0024_manual_albums"
    with c.store.read() as tx:
        assert (
            tx.connection.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE name='tag_prediction_artifacts'"
            ).scalar_one()
            == ddl
        )
        assert not tx.connection.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE name='tag_execution_recipes'"
        ).first()
        assert tx.connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
