"""Independent R3 boundary probes; only generated temporary data is used."""

import io
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from filelock import FileLock
from PIL import Image
from sqlalchemy import text
from test_annotations_api import post
from test_local_browse import setup

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings
from services.desktop.runtime_controller import RuntimeController, offline


@pytest.mark.parametrize("payload", [[], "stale-session", 1])
def test_malformed_session_is_not_a_live_runtime(tmp_path, payload):
    settings = Settings(data_dir=tmp_path / "runtime-data")
    folder = settings.data_dir / "runtime"
    folder.mkdir(parents=True)
    (folder / "session.json").write_text(json.dumps(payload), encoding="utf-8")
    assert RuntimeController().probe(settings) is None


def test_unrelated_malformed_http_status_cannot_become_a_live_runtime(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "runtime-data")
    folder = settings.data_dir / "runtime"
    folder.mkdir(parents=True)
    (folder / "session.json").write_text(
        json.dumps({"token": "synthetic", "url": "http://127.0.0.1:8765", "epoch": "synthetic"}),
        encoding="utf-8",
    )

    class Opener:
        def open(self, request, timeout):
            return io.BytesIO(b"[]")

    monkeypatch.setattr(
        "services.desktop.runtime_controller.urllib.request.build_opener", lambda *a: Opener()
    )
    assert RuntimeController().probe(settings) is None


@pytest.mark.parametrize("name", ["app.lock", "runtime/worker.lock"])
def test_offline_maintenance_requires_both_runtime_locks(tmp_path, name):
    settings = Settings(data_dir=tmp_path / "runtime-data")
    (settings.data_dir / "runtime").mkdir(parents=True)
    with FileLock(str(settings.data_dir / name), timeout=0):
        with pytest.raises(PVIError) as caught, offline(settings):
            pytest.fail("An active runtime lock must prevent offline work")
    assert caught.value.code == "RUNTIME_BUSY"


def test_relocation_preserves_file_asset_and_user_facts_and_replays_once(container, client, source, tmp_path):
    from services.desktop.path_recovery import PathRecoveryController

    library = setup(container, client, source)
    asset = client.get("/api/assets").json()["items"][0]
    post(
        client,
        f"/api/assets/{asset['asset_id']}/organization",
        {
            "expected_revision": 0,
            "favorite": True,
            "note": "synthetic preserved note",
        },
    )
    with container.store.read() as tx:
        before = container.assets.path_recovery_snapshot(tx, library["library_id"])
        facts = container.assets.organization(tx, asset["asset_id"])
    moved = tmp_path / "moved-root"
    assert source.resolve().is_relative_to(tmp_path.resolve()) and moved.resolve().is_relative_to(
        tmp_path.resolve()
    )
    source.rename(moved)
    control = PathRecoveryController(container.settings)
    assert control.diagnose(library["library_id"])["root_state"] == "UNAVAILABLE"
    preview = control.preview(library["library_id"], str(moved))
    assert preview["mapping"]["can_apply"]
    saved = control.apply(preview, "review-path-relocation")
    assert control.apply(preview, "review-path-relocation") == saved
    assert control.resolve("review-path-relocation")["result"] == saved
    with container.store.read() as tx:
        after = container.assets.path_recovery_snapshot(tx, library["library_id"])
        assert container.assets.organization(tx, asset["asset_id"]) == facts
        assert tx.connection.execute(text("SELECT count(*) FROM assets")).scalar() == 1
    assert after["files"][0]["file_id"] == before["files"][0]["file_id"]
    assert after["files"][0]["asset_id"] == before["files"][0]["asset_id"]
    assert after["library"]["revision"] == before["library"]["revision"] + 1
    assert (moved / "blue.png").is_file() and not source.exists()


def test_wrong_content_or_target_changed_after_preview_never_rebinds(container, client, source, tmp_path):
    from services.desktop.path_recovery import PathRecoveryController

    library = setup(container, client, source)
    target = tmp_path / "candidate-root"
    shutil.copytree(source, target)
    control = PathRecoveryController(container.settings)
    preview = control.preview(library["library_id"], str(target))
    Image.new("RGB", (80, 60), "red").save(target / "blue.png")
    with pytest.raises(PVIError) as error:
        control.apply(preview, "review-stale-target")
    assert error.value.code == "PATH_RECOVERY_STALE"
    wrong = control.preview(library["library_id"], str(target))
    assert wrong["mapping"]["counts"]["CHANGED"] == 1
    with pytest.raises(PVIError) as error:
        control.apply(wrong, "review-wrong-content")
    assert error.value.code == "PATH_RECOVERY_INCOMPLETE"
    with container.store.read() as tx:
        assert container.assets.libraries(tx)[0]["root"] == str(source)
    assert control.resolve("review-stale-target")["state"] == "NOT_FOUND"


def test_root_recovery_refuses_unscoped_pending_read_jobs(container, client, source, tmp_path):
    from services.desktop.path_recovery import PathRecoveryController

    library = setup(container, client, source)
    target = tmp_path / "candidate-root"
    shutil.copytree(source, target)
    with container.store.write() as tx:
        container.jobs.submit_rendition(tx, {"payload_version": 1})
    with pytest.raises(PVIError) as error:
        PathRecoveryController(container.settings).preview(library["library_id"], str(target))
    assert error.value.code == "PATH_RECOVERY_JOBS_PENDING"


def test_maintenance_refuses_disabled_original_root_and_bad_backup_before_target_creation(
    container,
    client,
    source,
    tmp_path,
):
    from services.desktop import maintenance

    library = setup(container, client, source)
    with container.store.write() as tx:
        container.assets.set_enabled(tx, library["library_id"], False, library["revision"])
    inside_original = source / "backup-must-not-exist"
    with pytest.raises(PVIError) as error:
        maintenance.backup(container.settings, inside_original)
    assert error.value.code == "MAINTENANCE_TARGET_OVERLAP" and not inside_original.exists()
    backup = tmp_path / "verified-backup"
    saved = maintenance.backup(container.settings, backup)
    with (backup / "pvi.sqlite3").open("ab") as stream:
        stream.write(b"synthetic corruption")
    target = tmp_path / "restore-must-not-exist"
    with pytest.raises(PVIError) as error:
        maintenance.restore(container.settings, backup, target, saved["manifest_checksum"])
    assert error.value.code == "BACKUP_CORRUPT" and not target.exists()


def test_cache_cleanup_rejects_stale_preview_and_keeps_authoritative_or_unknown_files(container):
    from services.desktop import maintenance

    data = container.settings.data_dir
    model = data / "model-input-cache"
    model.mkdir()
    cache = model / ("a" * 64 + ".input")
    cache.write_bytes(b"synthetic disposable")
    unknown = model / "user-note.txt"
    unknown.write_bytes(b"keep unknown")
    outputs = data / "tag-predictions"
    outputs.mkdir(exist_ok=True)
    authority = outputs / "do-not-delete.json"
    authority.write_bytes(b"synthetic authority")
    preview = maintenance.preview_cache(container.settings)
    cache.write_bytes(b"changed disposable")
    with pytest.raises(PVIError) as error:
        maintenance.clean_cache(container.settings, preview["preview_checksum"])
    assert error.value.code == "CACHE_PREVIEW_STALE" and cache.exists()
    current = maintenance.preview_cache(container.settings)
    result = maintenance.clean_cache(container.settings, current["preview_checksum"])
    assert result["deleted"] == 1 and not cache.exists()
    assert unknown.read_bytes() == b"keep unknown"
    assert authority.read_bytes() == b"synthetic authority"


def test_path_panel_cannot_commit_a_preview_after_switching_data_directory(tmp_path, monkeypatch):
    from legacy_ui.recovery import PathRecoveryPanel

    from services.desktop.path_recovery import PathRecoveryController

    first = Settings(data_dir=tmp_path / "first-data")
    second = Settings(data_dir=tmp_path / "second-data")
    panel = SimpleNamespace(
        prepared=(PathRecoveryController(first), {"mapping": {"file_count": 1}}),
        settings_getter=lambda: second,
    )
    panel.current = lambda controller: PathRecoveryPanel.current(panel, controller)
    panel.invalidate = lambda: setattr(panel, "prepared", None)
    monkeypatch.setattr(
        "legacy_ui.recovery.messagebox.askyesno",
        lambda *a, **kw: pytest.fail("Wrong-store preview must be rejected before confirmation"),
    )
    with pytest.raises(PVIError) as caught:
        PathRecoveryPanel.apply(panel)
    assert caught.value.code == "PATH_RECOVERY_SETTINGS_CHANGED" and panel.prepared is None


def test_cache_fingerprint_never_loads_an_entire_disposable_file(container, monkeypatch):
    from services.desktop import maintenance

    folder = container.settings.data_dir / "model-input-cache"
    folder.mkdir()
    payload = folder / ("b" * 64 + ".input")
    with payload.open("wb") as stream:
        for _ in range(128):
            stream.write(b"x" * 65536)
    monkeypatch.setattr(
        type(payload), "read_bytes", lambda *a: pytest.fail("Cache inventory must stream SHA")
    )
    result = maintenance.preview_cache(container.settings)
    assert result["file_count"] == 1 and result["byte_count"] == 8 * 1024**2


@pytest.mark.skipif(os.name != "nt", reason="Windows junction boundary")
def test_restore_rejects_a_target_junction_inserted_after_controller_preflight(
    container,
    client,
    source,
    tmp_path,
    monkeypatch,
):
    from pvi_core.platform.adapters import maintenance as backend
    from services.desktop import maintenance

    setup(container, client, source)
    protected = source / "empty-original-folder"
    protected.mkdir()
    backup = tmp_path / "backup"
    checked = maintenance.backup(container.settings, backup)
    target = tmp_path / "new-restore-directory"
    restore = backend.restore

    def replace_after_preflight(src, destination):
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(destination), str(protected)],
            check=True,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return restore(src, destination)

    monkeypatch.setattr(backend, "restore", replace_after_preflight)
    try:
        with pytest.raises(PVIError):
            maintenance.restore(container.settings, backup, target, checked["manifest_checksum"])
        assert not list(protected.iterdir())
    finally:
        if target.exists():
            assert target.lstat().st_file_attributes & 0x400
            target.rmdir()  # Remove only our junction; never traverse the original folder.


@pytest.mark.skipif(os.name != "nt", reason="Windows junction boundary")
def test_backup_refuses_an_authoritative_folder_redirected_to_originals(
    container,
    client,
    source,
    tmp_path,
):
    from services.desktop import maintenance

    setup(container, client, source)
    redirected = container.settings.data_dir / "tag-predictions"
    if redirected.exists():
        assert not list(redirected.iterdir())
        redirected.rmdir()
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(redirected), str(source)],
        check=True,
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    target = tmp_path / "must-not-contain-originals"
    try:
        with pytest.raises(PVIError):
            maintenance.backup(container.settings, target)
        assert not (target / "tag-predictions/blue.png").exists()
        assert (source / "blue.png").is_file()
    finally:
        assert redirected.lstat().st_file_attributes & 0x400
        redirected.rmdir()


def test_profile_temporary_collision_never_deletes_a_preexisting_file(tmp_path, monkeypatch):
    from services.desktop.runtime_controller import write_profile

    settings = Settings(data_dir=tmp_path / "data")
    occupied = tmp_path / "collision-review.tmp"
    occupied.write_bytes(b"preexisting profile temp")
    monkeypatch.setattr("pvi_core.kernel.types.uid", lambda: "collision-review")
    with pytest.raises((OSError, PVIError)):
        write_profile(settings, tmp_path / "profile.toml")
    assert occupied.read_bytes() == b"preexisting profile temp"
    assert not (tmp_path / "profile.toml").exists()


def test_path_lookup_temporary_collision_never_deletes_a_preexisting_file(container, monkeypatch):
    from services.desktop.path_recovery import PathRecoveryController

    occupied = container.settings.data_dir / "runtime/collision-review.tmp"
    occupied.write_bytes(b"preexisting operation temp")
    monkeypatch.setattr("services.desktop.path_recovery.uid", lambda: "collision-review")
    with pytest.raises((OSError, PVIError)):
        PathRecoveryController(container.settings).remember("synthetic-operation")
    assert occupied.read_bytes() == b"preexisting operation temp"
