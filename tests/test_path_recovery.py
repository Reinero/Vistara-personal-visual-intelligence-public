"""R3 source paths are synthetic; recovery changes registration, never originals."""

import hashlib
import shutil
from pathlib import Path

import pytest
from filelock import FileLock
from legacy_ui.recovery import PathRecoveryPanel
from PIL import Image
from test_local_browse import setup

from pvi_core.bootstrap.container import maintenance
from pvi_core.kernel.types import PVIError, uid
from services.desktop.path_recovery import PathRecoveryController


def state(c, library_id):
    with c.store.read() as tx:
        return c.assets.path_recovery_snapshot(tx, library_id)


def test_root_relocation_preserves_ids_organization_and_backup(container, client, source, tmp_path):
    (source / "copy.png").write_bytes((source / "blue.png").read_bytes())
    lib = setup(container, client, source)
    aid = state(container, lib["library_id"])["files"][0]["asset_id"]
    with container.store.write() as tx:
        container.assets.organize(tx, aid, favorite=True, note="keep my fact", expected=0)
    before = state(container, lib["library_id"])
    target = tmp_path / "relocated"
    shutil.copytree(source, target)
    originals = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}
    controller = PathRecoveryController(container.settings)
    preview = controller.preview(lib["library_id"], str(target))
    assert preview["mapping"]["counts"]["MATCHED"] == 2
    key = uid()
    controller.remember(key)
    result = controller.apply(preview, key)
    assert controller.apply(preview, key) == result
    assert controller.resolve(key)["result"] == result and controller.remembered() == key
    after = state(container, lib["library_id"])
    assert [r["file_id"] for r in before["files"]] == [r["file_id"] for r in after["files"]]
    assert [r["asset_id"] for r in before["files"]] == [r["asset_id"] for r in after["files"]]
    assert all(Path(r["normalized_path"]).parent == target for r in after["files"])
    with container.store.read() as tx:
        assert container.assets.organization(tx, aid)["note"] == "keep my fact"
        assert container.assets.organization(tx, aid)["favorite"]
    assert originals == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")


def test_unavailable_root_diagnostic_does_not_mark_files_missing(container, client, source, tmp_path):
    lib = setup(container, client, source)
    before = state(container, lib["library_id"])
    source.rename(tmp_path / "temporarily-disconnected")
    report = PathRecoveryController(container.settings).diagnose(lib["library_id"])
    assert report["root_state"] == "UNAVAILABLE" and report["read_only"]
    assert state(container, lib["library_id"]) == before


@pytest.mark.parametrize("damage", ["missing", "changed", "unverified", "link"])
def test_no_partial_root_updates_for_unverified_or_conflicting_paths(
    container, client, source, tmp_path, damage
):
    lib = setup(container, client, source)
    target = tmp_path / "target"
    shutil.copytree(source, target)
    if damage == "missing":
        (target / "blue.png").unlink()
    elif damage == "changed":
        Image.new("RGB", (80, 60), "red").save(target / "blue.png")
    elif damage == "unverified":
        with container.store.write() as tx:
            container.assets.failed_file(tx, lib["library_id"], source / "broken.png", "DECODE_FAILED", "old")
    else:
        from unittest.mock import patch

        with patch("pvi_core.assets.adapters.path_recovery.has_link", return_value=True):
            report = PathRecoveryController(container.settings).preview(lib["library_id"], str(target))
        assert not report["mapping"]["can_apply"]
        return
    before = state(container, lib["library_id"])
    controller = PathRecoveryController(container.settings)
    report = controller.preview(lib["library_id"], str(target))
    assert not report["mapping"]["can_apply"]
    with pytest.raises(PVIError, match="存在缺失或内容冲突"):
        controller.apply(report, uid())
    assert state(container, lib["library_id"]) == before


@pytest.mark.parametrize("change", ["bytes", "catalog", "library", "target_root"])
def test_preview_changes_fail_before_update(container, client, source, tmp_path, change):
    lib = setup(container, client, source)
    target = tmp_path / "target"
    shutil.copytree(source, target)
    controller = PathRecoveryController(container.settings)
    preview = controller.preview(lib["library_id"], str(target))
    if change == "bytes":
        Image.new("RGB", (80, 60), "green").save(target / "blue.png")
    elif change == "target_root":
        target.rename(tmp_path / "old-target")
        shutil.copytree(source, target)
    elif change == "catalog":
        with container.store.write() as tx:
            container.store.bump(tx)
    else:
        with container.store.write() as tx:
            container.assets.set_enabled(tx, lib["library_id"], False, lib["revision"])
    before = state(container, lib["library_id"])
    with pytest.raises(PVIError) as exc:
        controller.apply(preview, uid())
    assert exc.value.code == "PATH_RECOVERY_STALE"
    assert state(container, lib["library_id"]) == before


def test_same_root_reverification_restores_readability_without_new_asset(container, client, source):
    lib = setup(container, client, source)
    before = state(container, lib["library_id"])
    with container.store.write() as tx:
        container.assets.invalidate_revision(
            tx, before["files"][0]["file_id"], before["files"][0]["revision"], "ASSET_FILE_MISSING"
        )
    controller = PathRecoveryController(container.settings)
    preview = controller.preview(lib["library_id"], str(source))
    controller.apply(preview, uid())
    after = state(container, lib["library_id"])
    assert after["files"][0]["status"] == "AVAILABLE"
    assert after["files"][0]["asset_id"] == before["files"][0]["asset_id"]


@pytest.mark.parametrize("lock", ["app.lock", "runtime/worker.lock"])
def test_active_runtime_locks_block_root_recovery(container, client, source, lock):
    lib = setup(container, client, source)
    with FileLock(str(container.settings.data_dir / lock), timeout=0), pytest.raises(PVIError) as exc:
        PathRecoveryController(container.settings).preview(lib["library_id"], str(source))
    assert exc.value.code == "RUNTIME_BUSY"


def test_old_scoped_retry_rejected_even_when_moved_root_keeps_inode(container, client, source, tmp_path):
    import test_scoped_preparations as prep

    from services.worker.main import run_worker

    lib = setup(container, client, source)
    prepared = prep.prepare(client, lib, {"include": [{"relative_path": "blue.png", "kind": "FILE"}]}, uid())
    run_worker(container, once=True)
    ready = prep.read(client, prepared)
    accepted = prep.post(
        client,
        "/api/ingest/batches",
        {
            "preparation_id": ready["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
            "mode": "IMPORT_ONLY",
        },
        uid(),
    ).json()
    cancelled = prep.post(
        client,
        f"/api/ingest/batches/{accepted['batch_id']}/cancel",
        {"expected_revision": accepted["revision"]},
        uid(),
    )
    assert cancelled.status_code == 200
    target = tmp_path / "same-inode"
    source.rename(target)
    controller = PathRecoveryController(container.settings)
    preview = controller.preview(lib["library_id"], str(target))
    controller.apply(preview, uid())
    current = client.get(f"/api/ingest/batches/{accepted['batch_id']}").json()
    assert current["available_actions"]["retry"] == {
        "allowed": False,
        "reason_code": "ROOT_RELOCATED_REPREPARE",
    }
    response = prep.post(
        client,
        f"/api/ingest/batches/{accepted['batch_id']}/retry",
        {"expected_revision": current["revision"]},
        uid(),
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "ROOT_RELOCATED_REPREPARE"


def test_path_panel_rejects_cross_configuration_commit_without_tk(container, tmp_path):
    controller = PathRecoveryController(container.settings)
    changed = container.settings.model_copy(update={"data_dir": tmp_path / "other"})
    panel = object.__new__(PathRecoveryPanel)
    panel.settings_getter = lambda: changed
    with pytest.raises(PVIError) as exc:
        panel.current(controller)
    assert exc.value.code == "PATH_RECOVERY_SETTINGS_CHANGED"


def test_declared_limits_fail_before_partial_mapping(container, client, source, monkeypatch):
    from pvi_core.assets.adapters import path_recovery

    lib = setup(container, client, source)
    before = state(container, lib["library_id"])
    monkeypatch.setattr(path_recovery, "MAX_BYTES", 1)
    with pytest.raises(PVIError) as exc:
        PathRecoveryController(container.settings).preview(lib["library_id"], str(source))
    assert exc.value.code == "PATH_RECOVERY_LIMIT"
    assert state(container, lib["library_id"]) == before


def test_path_panel_discards_preview_after_target_edit(container):
    from types import SimpleNamespace

    panel = object.__new__(PathRecoveryPanel)
    panel.settings_getter = lambda: container.settings
    panel.generation, panel.prepared = 0, None
    panel.commit = SimpleNamespace(configure=lambda **kw: None)
    panel.target = SimpleNamespace(get=lambda: "synthetic-target")
    panel.selected = lambda: "synthetic-library"
    controller = SimpleNamespace(
        settings=container.settings, preview=lambda *args: {"mapping": {"can_apply": True}}
    )
    panel.controller = lambda: controller
    calls, notices = [], []
    panel.run_task = lambda label, work, done: calls.append((work, done))
    panel.notify = notices.append
    panel.show = lambda value: pytest.fail("stale preview must not replace current UI")
    panel.preview()
    panel.invalidate()
    calls[0][1](calls[0][0]())
    assert panel.prepared is None and notices


def test_manual_members_and_tag_events_survive_relocation_and_backup(container, client, source, tmp_path):
    from test_annotations_api import post
    from test_manual_albums_contract import filled, members
    from test_source_sets_d2 import drain

    container.settings.modules.collections = True
    container.settings.modules.taxonomy = True
    container.tags.enabled = True
    album, ids = filled(container, client, source)
    concept = post(
        client,
        "/api/tags/concepts",
        {"canonical_name": "path fact", "slug": "path_fact", "type": "general"},
        status=201,
    )
    post(
        client,
        "/api/tags/corrections/v2",
        {
            "event_format_version": 2,
            "asset_id": ids[0],
            "scope": "GLOBAL",
            "target_key": {"concept_id": concept["concept_id"]},
            "action": "ADD_CONFIRMED",
            "expected_target_revision": 0,
        },
    )
    drain(container)
    with container.store.read() as tx:
        lib = container.assets.libraries(tx)[0]
    member_ids = [item["asset_id"] for item in members(client, album)["items"]]
    history_url = f"/api/tags/corrections/v2?asset_id={ids[0]}"
    events = client.get(history_url).json()["items"]
    target = tmp_path / "renamed-facts"
    source.rename(target)
    controller = PathRecoveryController(container.settings)
    controller.apply(controller.preview(lib["library_id"], str(target)), uid())
    assert [item["asset_id"] for item in members(client, album)["items"]] == member_ids
    assert client.get(history_url).json()["items"] == events
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "facts-backup")
    maintenance().restore(tmp_path / "facts-backup", tmp_path / "facts-restored")
