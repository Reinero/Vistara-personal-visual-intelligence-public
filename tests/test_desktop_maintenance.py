"""Offline desktop maintenance uses generated files and the production backup reader."""

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from filelock import FileLock

from pvi_core.bootstrap.container import maintenance as operations
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.kernel.types import PVIError
from services.desktop import maintenance
from legacy_ui.maintenance_panel import MaintenancePanel


def registered(container, source):
    with container.store.write() as tx:
        return container.assets.register(tx, str(source), "synthetic originals")


def test_desktop_backup_verify_restore_keeps_original_and_current_store(container, source, tmp_path):
    registered(container, source)
    original = (source / "blue.png").read_bytes()
    result = maintenance.backup(container.settings, tmp_path / "backup")
    assert result["verified"] and result["originals_included"] is False
    verified = maintenance.verify(container.settings, tmp_path / "backup")
    assert verified["manifest_checksum"] == result["manifest_checksum"]
    restored = maintenance.restore(
        container.settings, tmp_path / "backup", tmp_path / "restored", verified["manifest_checksum"]
    )
    assert restored["activated"] is False and restored["current_data_unchanged"]
    assert (tmp_path / "restored/db/pvi.sqlite3").is_file()
    assert (source / "blue.png").read_bytes() == original
    assert container.store.schema_version() == SCHEMA_HEAD


@pytest.mark.parametrize("lock_name", ["app.lock", "runtime/worker.lock"])
def test_running_runtime_or_worker_blocks_desktop_maintenance(container, tmp_path, lock_name):
    (container.settings.data_dir / "runtime").mkdir(exist_ok=True)
    with FileLock(str(container.settings.data_dir / lock_name), timeout=0):
        with pytest.raises(PVIError, match="停止服务") as error:
            maintenance.backup(container.settings, tmp_path / "refused")
    assert error.value.code == "RUNTIME_BUSY"
    assert not (tmp_path / "refused").exists()


def test_disabled_library_and_data_overlap_are_not_write_targets(container, source, tmp_path):
    lib = registered(container, source)
    with container.store.write() as tx:
        container.assets.set_enabled(tx, lib["library_id"], False, lib["revision"])
    for target in [source / "backup", container.settings.data_dir / "backup", tmp_path]:
        with pytest.raises(PVIError) as error:
            maintenance.backup(container.settings, target)
        assert error.value.code == "MAINTENANCE_TARGET_OVERLAP"
    assert not (source / "backup").exists()
    assert not (container.settings.data_dir / "backup").exists()


def test_corrupt_or_changed_backup_never_creates_restore_destination(container, tmp_path):
    backup = tmp_path / "backup"
    verified = maintenance.backup(container.settings, backup)
    with pytest.raises(PVIError) as error:
        maintenance.restore(container.settings, backup, tmp_path / "wrong-version", "0" * 64)
    assert error.value.code == "BACKUP_CHANGED" and not (tmp_path / "wrong-version").exists()
    with (backup / "pvi.sqlite3").open("ab") as stream:
        stream.write(b"corrupt synthetic backup")
    with pytest.raises(PVIError) as error:
        maintenance.restore(
            container.settings, backup, tmp_path / "corrupt-target", verified["manifest_checksum"]
        )
    assert error.value.code == "BACKUP_CORRUPT"
    assert not (tmp_path / "corrupt-target").exists()


def test_restore_refuses_existing_empty_target_and_library_from_backup(container, source, tmp_path):
    registered(container, source)
    backup = tmp_path / "backup"
    verified = maintenance.backup(container.settings, backup)
    empty = tmp_path / "existing-empty"
    empty.mkdir()
    with pytest.raises(PVIError) as error:
        maintenance.restore(container.settings, backup, empty, verified["manifest_checksum"])
    assert error.value.code == "MAINTENANCE_TARGET_EXISTS" and not any(empty.iterdir())
    with pytest.raises(PVIError):
        maintenance.restore(container.settings, backup, source / "restored", verified["manifest_checksum"])
    assert not (source / "restored").exists()


def caches(container):
    data = container.settings.data_dir
    files = [
        data / "thumbnails/thumb-v1-512" / ("1" * 64 + ".png"),
        data / "renditions-cache" / ("2" * 64 + ".json"),
        data / "renditions-cache" / ("2" * 64 + "-" + "3" * 64 + ".bin"),
        data / "model-input-cache" / ("4" * 64 + ".input"),
        data / "model-input-cache/access.json",
    ]
    retained = [
        data / "renditions-cache/user-notes.txt",
        data / "model-input-cache/unknown.tmp",
        data / "tag-predictions/authoritative.json",
        data / "ingest-manifests/authoritative.json",
        data / "indexes/authoritative.npy",
        data / "thumbnails/user-kept" / ("5" * 64 + ".png"),
    ]
    for path in files + retained:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic cache or protected artifact")
    return files, retained


def test_cache_preflight_is_read_only_cleanup_is_bounded_and_unknown_facts_remain(container):
    files, retained = caches(container)
    preview = maintenance.preview_cache(container.settings)
    assert preview["file_count"] == len(files)
    assert all(path.is_file() for path in files + retained)
    result = maintenance.clean_cache(container.settings, preview["preview_checksum"])
    assert result["deleted"] == len(files)
    assert all(not path.exists() for path in files)
    assert all(path.read_bytes() == b"synthetic cache or protected artifact" for path in retained)
    with pytest.raises(PVIError) as error:
        maintenance.clean_cache(container.settings, preview["preview_checksum"])
    assert error.value.code == "CACHE_PREVIEW_STALE"


def test_changed_cache_snapshot_refuses_before_any_delete(container):
    files, retained = caches(container)
    preview = maintenance.preview_cache(container.settings)
    files[-1].write_bytes(b"modified after preview")
    with pytest.raises(PVIError) as error:
        maintenance.clean_cache(container.settings, preview["preview_checksum"])
    assert error.value.code == "CACHE_PREVIEW_STALE"
    assert all(path.exists() for path in files + retained)


def test_hardlinked_cache_is_refused_and_original_unchanged(container, source):
    data = container.settings.data_dir
    root = data / "model-input-cache"
    root.mkdir()
    original = source / "blue.png"
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    os.link(original, root / ("a" * 64 + ".input"))
    with pytest.raises(PVIError) as error:
        maintenance.preview_cache(container.settings)
    assert error.value.code == "MAINTENANCE_UNSAFE_PATH"
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest


def test_cache_hash_reads_are_chunked(container, monkeypatch):
    files, _ = caches(container)
    original = Path.read_bytes
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda p: pytest.fail("cache must not read whole files") if p in files else original(p),
    )
    preview = maintenance.preview_cache(container.settings)
    assert preview["file_count"] == len(files)


def test_inspect_backup_is_read_only_and_restore_uses_same_validator(container, tmp_path, monkeypatch):
    backup = tmp_path / "backup"
    maintenance.backup(container.settings, backup)
    api = operations()
    manifest, schema = api.inspect_backup(backup)
    assert schema == SCHEMA_HEAD and "pvi.sqlite3" in manifest["files"]
    monkeypatch.setattr(
        api, "inspect_backup", lambda _: (_ for _ in ()).throw(PVIError("INJECTED_CHECK", "拒绝", 409))
    )
    with pytest.raises(PVIError):
        api.restore(backup, tmp_path / "not-created")
    assert not (tmp_path / "not-created").exists()


def test_maintenance_panel_callbacks_drive_verified_restore_without_switching_settings(
    container, tmp_path, monkeypatch
):
    class Value:
        def __init__(self, value=""):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    messages = []
    panel = SimpleNamespace(
        settings_getter=lambda: container.settings,
        _settings=lambda: container.settings,
        backup_path=Value(str(tmp_path / "panel-backup")),
        source_path=Value(str(tmp_path / "panel-backup")),
        restore_path=Value(str(tmp_path / "panel-restored")),
        summary=Value(),
        verified=None,
        notify=messages.append,
        run_task=lambda label, work, done: done(work()),
    )
    monkeypatch.setattr("legacy_ui.maintenance_panel.messagebox.askyesno", lambda *a, **kw: True)
    MaintenancePanel._backup(panel)
    MaintenancePanel._verify(panel)
    assert panel.verified and "完整校验通过" in panel.summary.get()
    MaintenancePanel._restore(panel)
    assert (tmp_path / "panel-restored/db/pvi.sqlite3").is_file()
    assert container.settings.data_dir.name == "runtime-data"
    assert "当前目录未切换" in messages[-1]


@pytest.mark.parametrize("fail", [False, True])
def test_desktop_old_database_migration_backs_up_before_upgrade(tmp_path, monkeypatch, fail):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    from pvi_core.platform.adapters.database import Database
    from pvi_core.platform.config import Settings

    settings = Settings(data_dir=tmp_path / "old-data")
    store = Database(settings.data_dir)
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0001_foundation")
        conn.execute(text("INSERT INTO app_state(name,value) VALUES('local_user_id','kept-owner')"))
    store.engine.dispose()
    if fail:
        monkeypatch.setattr(
            Database,
            "initialize",
            lambda _: (_ for _ in ()).throw(RuntimeError("injected migration failure")),
        )
        with pytest.raises(PVIError) as error:
            maintenance.migrate(settings, tmp_path / "before-upgrade")
        assert error.value.code == "DATABASE_MIGRATION_FAILED"
    else:
        result = maintenance.migrate(settings, tmp_path / "before-upgrade")
        assert result["migrated"] and result["schema"] == SCHEMA_HEAD
    _, revision = operations().inspect_backup(tmp_path / "before-upgrade")
    assert revision == "0001_foundation"
    with closing_sqlite(settings.data_dir / "db/pvi.sqlite3") as db:
        assert db.execute("SELECT value FROM app_state WHERE name='local_user_id'").fetchone() == (
            "kept-owner",
        )


def closing_sqlite(path):
    import sqlite3
    from contextlib import closing

    return closing(sqlite3.connect(path))


def test_current_database_migration_is_noop(container, tmp_path):
    result = maintenance.migrate(container.settings, tmp_path / "unused-backup")
    assert result["already_current"] and not result["migrated"]
    assert not (tmp_path / "unused-backup").exists()


def test_panel_invalid_settings_are_reported_before_any_maintenance():
    messages = []
    panel = SimpleNamespace(
        settings_getter=lambda: (_ for _ in ()).throw(ValueError("invalid settings")),
        notify=messages.append,
        summary=SimpleNamespace(set=messages.append),
    )
    assert MaintenancePanel._settings(panel) is None
    assert "未执行维护" in messages[-1]


@pytest.mark.skipif(os.name != "nt", reason="Windows junction race boundary")
@pytest.mark.parametrize("operation", ["backup", "restore"])
def test_late_junction_between_controller_and_core_never_writes_library(
    container, source, tmp_path, monkeypatch, operation
):
    import subprocess

    registered(container, source)
    backup = tmp_path / "good-backup"
    verified = maintenance.backup(container.settings, backup)
    victim = source / "empty-original-directory"
    victim.mkdir()
    target = tmp_path / "late-target"
    core = operations()
    original = getattr(core, operation)

    def replaced(*args, **kwargs):
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(target), str(victim)],
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert result.returncode == 0, result.stderr
        return original(*args, **kwargs)

    monkeypatch.setattr(core, operation, replaced)
    try:
        with pytest.raises(PVIError):
            if operation == "backup":
                maintenance.backup(container.settings, target)
            else:
                maintenance.restore(container.settings, backup, target, verified["manifest_checksum"])
        assert not list(victim.iterdir())
    finally:
        if target.exists():
            os.rmdir(target)  # Remove only the synthetic junction, never its target.


@pytest.mark.skipif(os.name != "nt", reason="Windows artifact directory junction")
def test_authoritative_directory_junction_cannot_copy_original_into_backup(container, source, tmp_path):
    import subprocess

    fake = container.settings.data_dir / "tag-predictions"
    if fake.exists():
        assert not any(fake.iterdir())
        fake.rmdir()
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(fake), str(source)],
        capture_output=True,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    try:
        with pytest.raises(PVIError) as error:
            maintenance.backup(container.settings, tmp_path / "refused-backup")
        assert error.value.code == "INVALID_ARTIFACT_PATH"
        assert not list((tmp_path / "refused-backup").rglob("*.png"))
        assert (source / "blue.png").is_file()
    finally:
        os.rmdir(fake)
