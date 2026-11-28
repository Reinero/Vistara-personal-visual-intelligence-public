from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.database import Database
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
    assert store.schema_version() == "0034_source_input_artifact"
    with store.read() as tx:
        assert (
            tx.connection.execute(text("SELECT value FROM app_state WHERE name='local_user_id'")).scalar_one()
            == "keep-me"
        )
        assert store.active(tx)["artifact_id"] is None
    store.engine.dispose()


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
