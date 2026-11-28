# ruff: noqa: F811
import hashlib
import json
from pathlib import Path

import pytest
from test_auto_tags import tagged  # noqa: F401
from test_tag_projection import projected  # noqa: F401

from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters import maintenance


@pytest.mark.parametrize("fault", ["source_changes", "destination_corrupt", "later_artifact_failure"])
def test_restore_verifies_copied_bytes_before_database_publication(container, tmp_path, monkeypatch, fault):
    backup = tmp_path / "backup"
    artifact = container.settings.data_dir / "tag-predictions" / "synthetic.json"
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text("{}")
    maintenance.backup(container.store, container.settings.data_dir, backup)
    original = hashlib.sha256(container.store.path.read_bytes()).hexdigest()
    copy = maintenance.shutil.copy2

    def faulty_copy(source, destination):
        source, destination = Path(source), Path(destination)
        if fault == "source_changes" and source.name == "pvi.sqlite3":
            source.write_bytes(b"synthetic concurrent modification")
        if fault == "later_artifact_failure" and source.name == "synthetic.json":
            raise OSError("synthetic artifact disk full")
        result = copy(source, destination)
        if fault == "destination_corrupt" and source.name == "pvi.sqlite3":
            destination.write_bytes(b"synthetic copy corruption")
        return result

    monkeypatch.setattr(maintenance.shutil, "copy2", faulty_copy)
    target = tmp_path / "target"
    with pytest.raises(PVIError) as error:
        maintenance.restore(backup, target)
    assert error.value.code == "RESTORE_INCOMPLETE"
    assert not (target / "db/pvi.sqlite3").exists()
    assert hashlib.sha256(container.store.path.read_bytes()).hexdigest() == original


@pytest.mark.parametrize(
    "ref", ["thumbnails/../alias.png", "thumbnails/./alias.png", "thumbnails//alias.png"]
)
def test_restore_rejects_noncanonical_manifest_paths_before_creating_target(container, tmp_path, ref):
    backup = tmp_path / "backup"
    maintenance.backup(container.store, container.settings.data_dir, backup)
    (backup / "thumbnails").mkdir()
    artifact = backup / ref
    artifact.write_bytes(b"synthetic")
    manifest_path = backup / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][ref] = hashlib.sha256(artifact.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    target = tmp_path / "target"
    with pytest.raises(PVIError) as error:
        maintenance.restore(backup, target)
    assert error.value.code == "BACKUP_CORRUPT"
    assert not target.exists()


def test_restore_file_target_is_controlled_error(container, tmp_path):
    backup = tmp_path / "backup"
    maintenance.backup(container.store, container.settings.data_dir, backup)
    target = tmp_path / "file-target"
    target.write_text("preserve")
    with pytest.raises(PVIError) as error:
        maintenance.restore(backup, target)
    assert error.value.code == "RESTORE_TARGET_NOT_EMPTY"
    assert target.read_text() == "preserve"


@pytest.mark.parametrize("stage", ["backup", "restore"])
@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_required_prediction_outputs_cannot_be_omitted_or_changed(projected, tmp_path, stage, damage):
    c = projected[0][0]
    backup = tmp_path / "required-backup"
    if stage == "restore":
        maintenance.backup(c.store, c.settings.data_dir, backup)
    root = c.settings.data_dir if stage == "backup" else backup
    artifact = next((root / "tag-predictions").glob("*.json"))
    if damage == "missing":
        artifact.unlink()
    else:
        artifact.write_text("{}")
    if stage == "restore":
        manifest_path = backup / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        ref = artifact.relative_to(root).as_posix()
        if damage == "missing":
            del manifest["files"][ref]
        else:
            manifest["files"][ref] = hashlib.sha256(artifact.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(PVIError) as error:
        if stage == "backup":
            maintenance.backup(c.store, c.settings.data_dir, backup)
        else:
            maintenance.restore(backup, tmp_path / "required-target")
    assert error.value.code == "BACKUP_CORRUPT"
    if stage == "backup":
        assert not (backup / "manifest.json").exists()
    else:
        assert not (tmp_path / "required-target").exists()


def test_prediction_output_checksum_uses_canonical_json(projected, tmp_path):
    c = projected[0][0]
    artifact = next((c.settings.data_dir / "tag-predictions").glob("*.json"))
    artifact.write_text(json.dumps(json.loads(artifact.read_text()), indent=4), encoding="utf-8")
    backup = tmp_path / "canonical-backup"
    maintenance.backup(c.store, c.settings.data_dir, backup)
    maintenance.restore(backup, tmp_path / "canonical-target")
