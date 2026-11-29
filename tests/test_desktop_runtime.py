"""Real temporary supervisor lifecycle plus safe first-setup contracts."""

import json
import os
import socket

import pytest

from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.platform.config import Settings, load_settings
from services.desktop.runtime_controller import (
    RuntimeController,
    initialize,
    offline,
    remember_profile,
    write_profile,
)


def test_managed_profile_preserves_config_and_initializer_refuses_existing_data(tmp_path):
    settings = Settings(data_dir=tmp_path / "data")
    settings.modules.taxonomy = True
    settings.modules.collections = True
    config = write_profile(settings, tmp_path / "profiles/config.toml")
    assert load_settings(config) == settings
    result = initialize(settings)
    assert result["schema"] == SCHEMA_HEAD
    with pytest.raises(PVIError) as caught:
        initialize(settings)
    assert caught.value.code == "INITIALIZE_TARGET_NOT_EMPTY"
    (settings.data_dir / "sentinel").write_text("keep")
    with pytest.raises(PVIError):
        initialize(settings)
    assert (settings.data_dir / "sentinel").read_text() == "keep"
    preferences = tmp_path / "preferences"
    preferences.mkdir()
    original = tmp_path / "original"
    original.write_bytes(b"synthetic-original-unchanged")
    os.link(original, preferences / "last-profile.json")
    with pytest.raises(PVIError) as caught:
        remember_profile(preferences, config)
    assert caught.value.code == "CONFIG_PATH_UNSAFE"
    assert original.read_bytes() == b"synthetic-original-unchanged"


def test_auth_runtime_status_is_read_only_and_contains_no_token(client, container):
    before = container.store.epoch()
    response = client.get("/api/runtime/status")
    assert response.status_code == 200
    assert response.json()["epoch"] == before
    assert response.json()["data_dir"] == str(container.settings.data_dir)
    assert "token" not in response.json()
    assert client.get("/api/runtime/status", headers={"Authorization": ""}).status_code == 401


def test_nonexistent_stop_does_not_create_a_data_directory(tmp_path):
    settings = Settings(data_dir=tmp_path / "never-created")
    assert RuntimeController().stop(settings) == {"state": "STOPPED"}
    assert not settings.data_dir.exists()
    with pytest.raises(PVIError) as caught, offline(settings):
        pytest.fail("No implicit initialization")
    assert caught.value.code == "DATA_DIRECTORY_MISSING"


def test_stale_or_foreign_session_url_is_not_opened(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "data")
    folder = settings.data_dir / "runtime"
    folder.mkdir(parents=True)
    (folder / "session.json").write_text(
        json.dumps(
            {
                "url": "https://example.invalid",
                "token": "synthetic",
                "epoch": "synthetic",
                "pid": 1,
            }
        )
    )
    monkeypatch.setattr("urllib.request.build_opener", lambda *a: pytest.fail("No request to a foreign URL"))
    assert RuntimeController().probe(settings) is None


def test_real_hidden_supervisor_start_attach_stop_and_restart(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(data_dir=tmp_path / "data", api={"port": port})
    initialize(settings)
    config = write_profile(settings, tmp_path / "profile.toml")
    controller = RuntimeController()
    try:
        first = controller.start(config)
        assert first["status"]["epoch"]
        assert first["status"]["data_dir"] == str(settings.data_dir)
        process = controller.child
        attached = RuntimeController().start(config)
        assert attached["status"]["epoch"] == first["status"]["epoch"]
        with pytest.raises(PVIError) as caught, offline(settings):
            pytest.fail("Running services cannot be maintained")
        assert caught.value.code == "RUNTIME_BUSY"
        assert controller.stop(settings)["state"] == "STOPPED"
        assert process.wait(timeout=5) == 0
        assert not (settings.data_dir / "runtime/session.json").exists()
        second = controller.start(config)
        assert second["status"]["epoch"] != first["status"]["epoch"]
        assert controller.stop(settings)["state"] == "STOPPED"
    finally:
        if controller.child and controller.child.poll() is None:
            controller.stop(settings)
            controller.child.wait(timeout=5)


def test_pending_owned_start_does_not_spawn_a_second_process(tmp_path, monkeypatch):
    from types import SimpleNamespace

    settings = Settings(data_dir=tmp_path / "data")
    config = write_profile(settings, tmp_path / "profile.toml")
    controller = RuntimeController()
    child = SimpleNamespace(poll=lambda: None)
    controller.child = child
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("No duplicate supervisor"))
    with pytest.raises(PVIError) as caught:
        controller.start(config)
    assert caught.value.code == "START_PENDING" and controller.child is child


def test_old_database_is_explained_before_spawning_a_hidden_process(tmp_path, monkeypatch):
    from test_entry_independent_review import old_library

    settings, config, _ = old_library(tmp_path)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("No doomed hidden startup"))
    with pytest.raises(PVIError) as caught:
        RuntimeController().start(config)
    assert caught.value.code == "SCHEMA_MISMATCH"
    assert "先备份再更新" in caught.value.message
