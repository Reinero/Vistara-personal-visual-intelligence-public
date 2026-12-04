"""Independent first-use and upgrade probes; all data is generated locally."""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from pvi_core.bootstrap.container import maintenance
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.database import SCHEMA_HEAD, Database
from pvi_core.platform.config import Settings, load_settings
from services.desktop.onboarding import Onboarding
from services.desktop.runtime_controller import write_profile


class Runtime:
    def __init__(self, failure=False):
        self.calls = []
        self.failure = failure

    def start(self, config):
        settings = load_settings(Path(config))
        self.calls.append(settings)
        if self.failure:
            raise PVIError("SYNTHETIC_START_FAILURE", "synthetic startup failure", 409)
        return {"url": f"http://127.0.0.1:{settings.api.port}/session#ticket=synthetic-only", "status": {}}


def old_library(tmp_path):
    settings = Settings(data_dir=tmp_path / "old-data")
    settings.modules.taxonomy = True
    settings.modules.collections = True
    originals = tmp_path / "pictures"
    originals.mkdir()
    (originals / "untouched.bin").write_bytes(b"synthetic original")
    store = Database(settings.data_dir)
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0017_read_integrity")
        conn.execute(text("INSERT INTO app_state(name,value) VALUES('local_user_id','original-owner')"))
        conn.execute(
            text(
                "INSERT INTO libraries(library_id,root,root_key,display_name,enabled,revision,created_at) "
                "VALUES('original-library',:r,:k,'Original collection',1,1,'2026-01-01')"
            ),
            {"r": str(originals), "k": str(originals).casefold()},
        )
    store.engine.dispose()
    config = write_profile(settings, tmp_path / "known.toml")
    return settings, config, originals


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_old_0017_is_read_only_until_confirmation_then_backup_precedes_upgrade(tmp_path):
    settings, config, originals = old_library(tmp_path)
    runtime = Runtime()
    service = Onboarding(preferences=tmp_path / "preferences", runtime=runtime)
    entry = service.select(config)
    database = settings.data_dir / "db/pvi.sqlite3"
    before = digest(database)
    inspected = service.inspect(entry)
    assert inspected["state"] == "NEEDS_UPGRADE"
    assert inspected["schema"] == "0017_read_integrity"
    assert inspected["library_count"] == 1
    assert digest(database) == before
    with pytest.raises(PVIError):
        service.open(entry, inspected["identity"])
    assert digest(database) == before and not runtime.calls
    result = service.open(entry, inspected["identity"], confirm_upgrade=True)
    assert runtime.calls and runtime.calls[0].modules.taxonomy
    backup = result["backup"]
    if isinstance(backup, dict):
        backup = backup.get("backup") or backup.get("source")
    _, revision = maintenance().inspect_backup(Path(backup))
    assert revision == "0017_read_integrity"
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == SCHEMA_HEAD
        assert (
            db.execute("SELECT value FROM app_state WHERE name='local_user_id'").fetchone()[0]
            == "original-owner"
        )
        assert db.execute("SELECT library_id,root FROM libraries").fetchone() == (
            "original-library",
            str(originals),
        )
    assert (originals / "untouched.bin").read_bytes() == b"synthetic original"


def test_failure_does_not_replace_last_successful_profile(container, tmp_path):
    preferences = tmp_path / "preferences"
    preferences.mkdir()
    prior = preferences / "last-profile.json"
    prior.write_text(json.dumps({"config": str(tmp_path / "previous-success.toml")}))
    before = prior.read_bytes()
    config = write_profile(container.settings, tmp_path / "current.toml")
    service = Onboarding(preferences=preferences, runtime=Runtime(failure=True))
    entry = service.select(config)
    with pytest.raises(PVIError):
        service.open(entry, service.inspect(entry)["identity"])
    assert prior.read_bytes() == before


def test_first_use_never_creates_app_data_inside_selected_originals(tmp_path):
    originals = tmp_path / "pictures"
    originals.mkdir()
    original = originals / "leave-me.png"
    original.write_bytes(b"synthetic bytes")
    service = Onboarding(preferences=tmp_path / "preferences", runtime=Runtime())
    for data in (originals, originals / "app-data", tmp_path):
        with pytest.raises(PVIError):
            service.create(originals, data_dir=data)
    assert list(originals.iterdir()) == [original]
    assert original.read_bytes() == b"synthetic bytes"


def test_first_use_registers_selected_root_without_scanning_or_predicting(tmp_path):
    from PIL import Image

    originals = tmp_path / "pictures"
    originals.mkdir()
    Image.new("RGB", (16, 18), "blue").save(originals / "example.png")
    before = digest(originals / "example.png")
    runtime = Runtime()
    service = Onboarding(preferences=tmp_path / "preferences", runtime=runtime)
    entry = service.create(originals, data_dir=tmp_path / "app-data")
    assert entry.new_library_id and not runtime.calls
    with sqlite3.connect(entry.settings.data_dir / "db/pvi.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM assets").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
        assert db.execute("SELECT root FROM libraries").fetchone()[0] == str(originals)
    assert digest(originals / "example.png") == before
    result = service.open(entry, service.inspect(entry)["identity"])
    assert "/session#ticket=" in result["url"]
    assert entry.new_library_id == result["entry"].new_library_id


def test_selected_config_change_invalidates_previous_upgrade_confirmation(tmp_path):
    settings, config, _ = old_library(tmp_path)
    service = Onboarding(preferences=tmp_path / "preferences", runtime=Runtime())
    entry = service.select(config)
    identity = service.inspect(entry)["identity"]
    settings.modules.collections = False
    write_profile(settings, config)
    with pytest.raises(PVIError):
        service.open(entry, identity, confirm_upgrade=True)
    with sqlite3.connect(settings.data_dir / "db/pvi.sqlite3") as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0017_read_integrity"


def test_invalid_profile_destination_is_rejected_before_upgrading_old_data(tmp_path):
    settings, config, originals = old_library(tmp_path)
    service = Onboarding(preferences=originals / "must-not-write-here", runtime=Runtime())
    entry = service.select(config)
    with pytest.raises(PVIError) as caught:
        service.open(entry, service.inspect(entry)["identity"], confirm_upgrade=True)
    assert caught.value.code == "ENTRY_PROFILE_OVERLAP"
    with sqlite3.connect(settings.data_dir / "db/pvi.sqlite3") as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0017_read_integrity"
    assert not list(tmp_path.glob("PVI-backup-before-update-*"))


def test_backup_failure_never_migrates_or_remembers_an_old_library(tmp_path, monkeypatch):
    from pvi_core.bootstrap import container as bootstrap

    settings, config, _ = old_library(tmp_path)
    runtime = Runtime()
    service = Onboarding(preferences=tmp_path / "preferences", runtime=runtime)
    entry = service.select(config)
    monkeypatch.setattr(
        bootstrap.maintenance(),
        "backup_for_upgrade",
        lambda *a, **k: (_ for _ in ()).throw(PVIError("SYNTHETIC_BACKUP_FAILURE", "failed", 409)),
    )
    with pytest.raises(PVIError):
        service.open(entry, service.inspect(entry)["identity"], confirm_upgrade=True)
    assert not runtime.calls
    assert not (service.preferences / "last-profile.json").exists()
    with sqlite3.connect(settings.data_dir / "db/pvi.sqlite3") as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0017_read_integrity"


def test_dependency_file_is_rejected_without_a_raw_validation_dump(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname="synthetic-secret-marker"\n', encoding="utf-8")
    service = Onboarding(preferences=tmp_path / "preferences", runtime=Runtime())
    with pytest.raises(PVIError) as caught:
        service.select(path)
    assert caught.value.code == "PROJECT_CONFIG_NOT_RUNTIME"
    assert "input_value" not in caught.value.message
    assert "synthetic-secret-marker" not in caught.value.message
    assert not (service.preferences / "last-profile.json").exists()


def test_unknown_config_requires_consent_and_does_not_resume_pending_work(container, source, tmp_path):
    runtime = Runtime()
    service = Onboarding(preferences=tmp_path / "preferences", runtime=runtime)
    entry = service.select(container.settings.data_dir)
    state = service.inspect(entry)
    assert state["requires_basic_confirmation"]
    assert not entry.settings.modules.vision_tagger
    assert not entry.settings.modules.evaluation_compute
    with pytest.raises(PVIError) as caught:
        service.open(entry, state["identity"])
    assert caught.value.code == "BASIC_MODE_CONFIRMATION_REQUIRED"
    with container.store.write() as tx:
        library = container.assets.register(tx, str(source), "pending original")
        container.workflows.queue(tx, library["library_id"], True)
    state = service.inspect(entry)
    assert state["pending_jobs"] > 0
    with pytest.raises(PVIError) as caught:
        service.open(entry, state["identity"], confirm_basic=True)
    assert caught.value.code == "ENTRY_CONFIG_REQUIRED"
    assert not runtime.calls


def test_legacy_saved_pointer_is_not_proof_of_successful_open(container, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "unrelated-default"))
    config = write_profile(container.settings, tmp_path / "current.toml")
    preferences = tmp_path / "preferences"
    preferences.mkdir()
    service = Onboarding(preferences=preferences, runtime=Runtime())
    pointer = preferences / "last-profile.json"
    for value in (
        {"config": str(config)},
        *({"config": str(config), "opened": flag} for flag in (False, "true", 1, None)),
    ):
        pointer.write_text(json.dumps(value), encoding="utf-8")
        assert not any(row["is_last"] for row in service.discover()["candidates"])
    pointer.write_text(json.dumps({"config": str(config), "opened": True}), encoding="utf-8")
    assert sum(row["is_last"] for row in service.discover()["candidates"]) == 1


def test_advanced_save_does_not_replace_a_known_successful_entry(container, tmp_path):
    from services.desktop.runtime_controller import remember_profile

    first = write_profile(container.settings, tmp_path / "opened.toml")
    changed = container.settings.model_copy(deep=True)
    changed.api.port += 1
    second = write_profile(changed, tmp_path / "saved-but-not-opened.toml")
    preferences = tmp_path / "preferences"
    remember_profile(preferences, first, opened=True)
    before = (preferences / "last-profile.json").read_bytes()
    remember_profile(preferences, second)
    assert (preferences / "last-profile.json").read_bytes() == before
    remember_profile(preferences, second, opened=True)
    assert json.loads((preferences / "last-profile.json").read_text()) == {
        "config": str(second),
        "opened": True,
    }
