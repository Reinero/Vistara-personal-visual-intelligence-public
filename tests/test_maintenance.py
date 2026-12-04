from array import array
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.types import PVIError
from pvi_core.people.distances import group_portrait, layout, load_square, replace_square
from pvi_core.platform.adapters.database import SCHEMA_HEAD, Database
from pvi_core.platform.config import Settings
from services.worker.main import run_worker


def test_upgrade_foundation_preserves_existing_state(tmp_path):
    store = Database(tmp_path / "data")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0001_foundation")
        conn.execute(text("INSERT INTO app_state(name,value) VALUES('local_user_id','keep-me')"))
    assert store.schema_version() == "0001_foundation"
    store.initialize()
    assert store.schema_version() == SCHEMA_HEAD
    with store.read() as tx:
        assert (
            tx.connection.execute(text("SELECT value FROM app_state WHERE name='local_user_id'")).scalar_one()
            == "keep-me"
        )
        assert store.active(tx)["artifact_id"] is None
    store.engine.dispose()


def test_upgrade_0045_preserves_distances_and_reopens_appended_rows(tmp_path):
    store = Database(tmp_path)
    store.path.parent.mkdir()
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    legacy = array("f", [0, 0.25, 0.25, 0])
    with store.engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0045_digikam_comments")
        conn.exec_driver_sql("UPDATE people_index SET revision=17,distances=?", (legacy.tobytes(),))
        conn.commit()
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.commit()
    store.check_schema(allow_old=True)
    store.initialize()
    with store.read() as tx:
        assert layout(tx) == ("people_distance_base", 2, 2)
        assert load_square(tx, 2) == legacy
        assert tx.connection.exec_driver_sql("SELECT revision FROM people_index").scalar_one() == 17
    with store.write() as tx:
        tx.connection.exec_driver_sql(
            "INSERT INTO people_distance_rows VALUES (?,?)", (2, array("f", [0.5, 0.125, 0]).tobytes()),
        )
    store.engine.dispose()

    reopened = Database(tmp_path)
    reopened.check_schema()
    with reopened.read() as tx:
        table, base, extent = layout(tx)
        assert (table, base, extent) == ("people_distance_base", 2, 3)
        matrix = array("f", [0, .25, .5, .25, 0, .125, .5, .125, 0])
        assert load_square(tx, 3) == matrix
        assert group_portrait(tx, table, base, ["a", "b", "c"], [0, 1, 2]) == ("b", [.25, 0, .125])
    with reopened.write() as tx:
        replace_square(tx, array("f", [0, .5, .5, 0]), 2)
    with reopened.read() as tx:
        assert layout(tx) == ("people_distance_base", 0, 2)
        assert load_square(tx, 2) == array("f", [0, .5, .5, 0])
    reopened.engine.dispose()


def test_backup_restore_keeps_assets_and_receipts(container, source, tmp_path):
    def action(tx):
        library = container.assets.register(tx, str(source), "test")
        container.workflows.queue(tx, library["library_id"])
        return 201, library

    result = container.store.mutate("POST", "/api/libraries", "persistent", {}, action)
    run_worker(container, once=True)
    operations = maintenance()
    operations.backup(container.store, container.settings.data_dir, tmp_path / "backup")
    operations.restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(Settings(data_dir=tmp_path / "restored"))
    assert restored.store.resolve("POST", "/api/libraries", "persistent")["result"] == result[1]
    with restored.store.read() as tx:
        assert len(restored.assets.list_assets(tx, [], False, "imported_desc", None, 10)["items"]) == 1
    with pytest.raises(PVIError, match="empty"):
        operations.restore(tmp_path / "backup", tmp_path / "restored")
    restored.store.engine.dispose()


def test_gc_only_unreferenced_cache_and_checksum_rejection(container, tmp_path):
    orphan = container.settings.data_dir / "thumbnails" / "orphan.png"
    orphan.write_bytes(b"cache")
    op = maintenance()
    assert op.gc_thumbnails(container.store, container.settings.data_dir)["orphaned_thumbnails"] == 1
    assert orphan.exists()
    assert op.gc_thumbnails(container.store, container.settings.data_dir, True)["deleted"] == 1
    op.backup(container.store, container.settings.data_dir, tmp_path / "backup")
    (tmp_path / "backup" / "pvi.sqlite3").write_bytes(b"corrupt")
    with pytest.raises(PVIError, match="checksum"):
        op.restore(tmp_path / "backup", tmp_path / "restore")
    assert not (tmp_path / "restore").exists()
