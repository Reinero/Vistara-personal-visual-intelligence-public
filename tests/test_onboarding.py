"""Entry workflow tests use only generated source folders and isolated databases."""

import hashlib
import json
import os
import socket
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings, load_settings
from services.desktop.onboarding import Entry, Onboarding
from services.desktop.runtime_controller import RuntimeController, write_profile


class FakeRuntime:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def start(self, path):
        self.calls.append(load_settings(path))
        if self.fail:
            raise PVIError("START_FAILED", "合成启动失败", 409)
        return {
            "url": f"http://127.0.0.1:{self.calls[-1].api.port}/session#ticket=synthetic",
            "status": {"worker_online": True},
        }


@pytest.fixture(autouse=True)
def isolate_default_app_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))


@pytest.fixture
def existing(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "default-home"))
    settings = Settings(data_dir=tmp_path / "data")
    c = build(settings, initialize=True)
    c.store.engine.dispose()
    return settings


def picture(folder):
    folder.mkdir()
    path = folder / "test.png"
    Image.new("RGB", (20, 18), "navy").save(path)
    return path


def read_db(settings, sql):
    with sqlite3.connect((settings.data_dir / "db/pvi.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        return db.execute(sql).fetchall()


def test_project_metadata_is_rejected_with_product_message(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text('[build-system]\nrequires = ["hatchling"]\n')
    with pytest.raises(PVIError) as caught:
        Onboarding(tmp_path / "prefs").select(path)
    assert caught.value.code == "PROJECT_CONFIG_NOT_RUNTIME"
    assert "项目依赖文件" in caught.value.message
    assert "pydantic" not in caught.value.message
    assert not (tmp_path / "prefs").exists()


def test_image_folder_is_not_mistaken_for_existing_database(tmp_path):
    source = tmp_path / "photos"
    original = picture(source)
    before = original.read_bytes()
    with pytest.raises(PVIError) as caught:
        Onboarding(tmp_path / "prefs").select(source)
    assert caught.value.code == "NOT_A_PVI_LIBRARY"
    assert "新建图库" in caught.value.message
    assert list(source.iterdir()) == [original] and original.read_bytes() == before


def test_create_registers_originals_but_does_not_scan_or_compute_and_opens_imports(tmp_path):
    source = tmp_path / "photos"
    original = picture(source)
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    runtime = FakeRuntime()
    flow = Onboarding(tmp_path / "prefs", runtime)
    phases = []
    entry = flow.create(
        source, data_dir=tmp_path / "data", progress=lambda phase, label: phases.append(phase)
    )
    assert entry.new_library_id
    assert read_db(entry.settings, "SELECT count(*) FROM jobs") == [(0,)]
    assert read_db(entry.settings, "SELECT count(*) FROM assets") == [(0,)]
    assert read_db(entry.settings, "SELECT count(*) FROM asset_files") == [(0,)]
    assert not (flow.preferences / "last-profile.json").exists()
    info = flow.inspect(entry)
    result = flow.open(entry, info["identity"])
    assert "/session#ticket=" in result["url"]
    assert runtime.calls and not runtime.calls[0].modules.vision_tagger
    assert phases == ["CREATING", "CREATED"]
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    pointer = json.loads((flow.preferences / "last-profile.json").read_text())
    assert load_settings(Path(pointer["config"])).data_dir == entry.data_dir
    candidates = flow.discover()["candidates"]
    assert sum(row["is_last"] for row in candidates) == 1


@pytest.mark.parametrize("relation", ["same", "data_child", "source_child"])
def test_create_rejects_overlapping_source_and_data_before_initialization(tmp_path, relation):
    source = tmp_path / "photos"
    picture(source)
    data = source if relation == "same" else source / "data" if relation == "data_child" else tmp_path
    with pytest.raises(PVIError):
        Onboarding(tmp_path / "prefs").create(source, data_dir=data)
    assert not (data / "db/pvi.sqlite3").exists()


def test_existing_data_without_config_requires_explicit_basic_mode(existing, tmp_path):
    runtime = FakeRuntime()
    flow = Onboarding(tmp_path / "prefs", runtime)
    entry = flow.select(existing.data_dir)
    state = flow.inspect(entry)
    assert entry.requires_basic_confirmation
    assert state["state"] == "READY"
    with pytest.raises(PVIError) as caught:
        flow.open(entry, state["identity"])
    assert caught.value.code == "BASIC_MODE_CONFIRMATION_REQUIRED"
    assert not runtime.calls
    result = flow.open(entry, state["identity"], confirm_basic=True)
    assert "/session#ticket=" in result["url"]
    assert not runtime.calls[0].modules.vision_tagger
    assert not runtime.calls[0].modules.evaluation_compute


def test_basic_mode_does_not_resume_pending_work_under_inferred_configuration(existing, tmp_path):
    flow = Onboarding(tmp_path / "prefs", FakeRuntime())
    c = build(existing)
    source = tmp_path / "photos"
    picture(source)
    with c.store.write() as tx:
        library = c.assets.register(tx, str(source), "合成待处理图库")
        c.workflows.queue(tx, library["library_id"], True)
    c.store.engine.dispose()
    entry = flow.select(existing.data_dir)
    state = flow.inspect(entry)
    assert state["pending_jobs"] == 1
    with pytest.raises(PVIError) as caught:
        flow.open(entry, state["identity"], confirm_basic=True)
    assert caught.value.code == "ENTRY_CONFIG_REQUIRED"
    assert not flow.runtime.calls


def test_empty_or_unrelated_toml_does_not_become_a_matching_default_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    settings = Settings()
    c = build(settings, initialize=True)
    c.store.engine.dispose()
    for filename, contents in (("empty.toml", ""), ("unrelated.toml", "config_version = 1\n")):
        path = tmp_path / filename
        path.write_text(contents)
        with pytest.raises(PVIError) as caught:
            Onboarding(tmp_path / "prefs").select(path)
        assert caught.value.code == "ENTRY_CONFIG_MISSING_LOCATION"
    assert Onboarding(tmp_path / "prefs").select(settings.data_dir).requires_basic_confirmation


def test_matching_configs_preserve_settings_and_equivalent_copies_do_not_force_a_choice(existing, tmp_path):
    settings = existing.model_copy(deep=True)
    settings.api.port = 18765
    settings.modules.taxonomy = True
    config = write_profile(settings, tmp_path / "first.toml")
    write_profile(settings, tmp_path / "equivalent.toml")
    flow = Onboarding(tmp_path / "prefs")
    entry = flow.select(existing.data_dir)
    assert entry.settings == settings and not entry.requires_basic_confirmation
    changed = settings.model_copy(deep=True)
    changed.api.port = 18766
    other = write_profile(changed, tmp_path / "different.toml")
    with pytest.raises(PVIError) as caught:
        flow.select(existing.data_dir)
    assert caught.value.code == "CONFIG_AMBIGUOUS"
    assert str(other) in caught.value.details["config_paths"]
    assert len(caught.value.details["config_paths"]) == 2
    assert flow.select(config).settings == settings


def test_profile_changed_after_inspection_does_not_start(existing, tmp_path):
    flow = Onboarding(tmp_path / "prefs", FakeRuntime())
    profile = write_profile(existing, tmp_path / "original.toml")
    entry = flow.select(profile)
    inspected = flow.inspect(entry)
    changed = existing.model_copy(deep=True)
    changed.api.port += 1
    write_profile(changed, profile)
    with pytest.raises(PVIError) as caught:
        flow.open(entry, inspected["identity"])
    assert caught.value.code == "ENTRY_CONTEXT_CHANGED"
    assert not flow.runtime.calls


def test_invalid_last_pointer_is_rejected_before_opening(existing, tmp_path):
    preferences = tmp_path / "prefs"
    preferences.mkdir()
    original = tmp_path / "keep-original"
    original.write_bytes(b"synthetic original unchanged")
    os.link(original, preferences / "last-profile.json")
    flow = Onboarding(preferences, FakeRuntime())
    entry = Entry(existing)
    with pytest.raises(PVIError) as caught:
        flow.open(entry, flow.inspect(entry)["identity"])
    assert caught.value.code == "ENTRY_PROFILE_INVALID"
    assert not flow.runtime.calls
    assert original.read_bytes() == b"synthetic original unchanged"
    assert not (preferences / "profiles").exists()


def test_fast_entry_uses_same_identity_as_exact_inspection(existing, tmp_path):
    flow = Onboarding(tmp_path / "prefs", FakeRuntime())
    entry = Entry(existing)
    exact = flow.inspect(entry)
    fast = flow.inspect(entry, count_assets=False)
    assert exact["asset_count"] == 0 and fast["asset_count"] is None
    assert fast["identity"] == exact["identity"]
    assert flow.open(entry, fast["identity"])["url"].startswith("http://127.0.0.1:")


def test_failed_start_keeps_last_successful_profile_and_only_offers_failed_profile_as_candidate(
    existing, tmp_path
):
    preferences = tmp_path / "prefs"
    good = Onboarding(preferences, FakeRuntime())
    entry = Entry(existing)
    good.open(entry, good.inspect(entry)["identity"])
    pointer = (preferences / "last-profile.json").read_bytes()
    failed_settings = existing.model_copy(deep=True)
    failed_settings.api.port += 1
    failing = Onboarding(preferences, FakeRuntime(fail=True))
    failed_entry = Entry(failed_settings)
    with pytest.raises(PVIError):
        failing.open(failed_entry, failing.inspect(failed_entry)["identity"])
    assert (preferences / "last-profile.json").read_bytes() == pointer
    candidates = failing.discover()["candidates"]
    assert len(candidates) == 2
    last = [row for row in candidates if row["is_last"]]
    assert len(last) == 1 and last[0]["entry"].settings.api.port == existing.api.port


def test_missing_last_profile_is_an_issue_not_a_new_default_database(tmp_path, monkeypatch):
    preferences = tmp_path / "prefs"
    preferences.mkdir()
    (preferences / "last-profile.json").write_text(json.dumps({"config": str(tmp_path / "gone.toml")}))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "default-home"))
    result = Onboarding(preferences).discover()
    assert result["issues"] and not result["candidates"]
    assert not (tmp_path / "default-home").exists()


def test_discovery_is_bounded_in_managed_profiles(existing, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "default-home"))
    preferences = tmp_path / "prefs"
    for i in range(21):
        write_profile(existing, preferences / "profiles" / f"{i}.toml")
    result = Onboarding(preferences).discover()
    assert not result["candidates"]
    assert any(row["code"] == "CONFIG_DISCOVERY_LIMIT" for row in result["issues"])


def test_new_entry_opens_real_runtime_and_remembers_only_verified_session(tmp_path):
    source = tmp_path / "photos"
    picture(source)
    runtime = RuntimeController()
    flow = Onboarding(tmp_path / "prefs", runtime)
    entry = flow.create(source, data_dir=tmp_path / "data")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = entry.settings.model_copy(deep=True)
    settings.api.port = port
    entry = replace(entry, settings=settings)
    try:
        result = flow.open(entry, flow.inspect(entry)["identity"])
        assert result["status"]["data_dir"] == str(entry.data_dir)
        assert "/session#ticket=" in result["url"]
        assert (flow.preferences / "last-profile.json").is_file()
    finally:
        if runtime.child is not None and runtime.child.poll() is None:
            runtime.stop(entry.settings)
            runtime.child.wait(timeout=5)
