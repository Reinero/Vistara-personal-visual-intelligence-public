"""Restore an old backup, upgrade copies and replay an acknowledged metadata edit."""

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from time import perf_counter

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.config import load_settings
from services.desktop.runtime_controller import write_profile


def fingerprint(db):
    with closing(sqlite3.connect(db)) as connection:
        schema = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
        report = {"schema": schema}
        for name, query in {
            "assets": "SELECT asset_id, sha256 FROM assets ORDER BY asset_id",
            "predictions": "SELECT prediction_id, asset_id, checksum FROM tag_prediction_artifacts ORDER BY prediction_id",
        }.items():
            digest = hashlib.sha256()
            count = 0
            for count, row in enumerate(connection.execute(query), start=1):
                digest.update(json.dumps(row, separators=(",", ":")).encode("utf8") + b"\n")
            report[name] = {"count": count, "ordered_sha256": digest.hexdigest()}
        return report


def migrate(profile):
    started = perf_counter()
    output = subprocess.check_output(
        [sys.executable, "-m", "services.cli.main", "migrate", "--config", str(profile)],
        encoding="utf8",
    )
    result = json.loads(output)
    return Path(result["backup"]), perf_counter() - started


def apply_note(settings):
    c = build(settings)
    try:
        with c.store.write() as tx:
            rows = c.assets.list_assets(tx, [], False, "imported_desc", None, 1)["items"]
            asset_id = rows[0]["asset_id"]
            current = c.assets.organization(tx, asset_id)
            receipt = c.assets.organize(
                tx,
                asset_id=asset_id,
                expected=current["revision"],
                note="capacity replay",
            )
            assert receipt["note"] == "capacity replay"
            return {"asset_id": asset_id, "revision": receipt["revision"], "note": receipt["note"]}
    finally:
        c.store.engine.dispose()


def trial(seed, config, folder):
    folder.mkdir()
    service = maintenance()
    primary = load_settings(config).model_copy(update={"data_dir": folder / "upgrade"})
    restored = service.restore(seed, primary.data_dir)
    before = fingerprint(primary.data_dir / "db/pvi.sqlite3")
    profile = write_profile(primary, folder / "upgrade.toml")
    rollback, first_s = migrate(profile)
    upgraded = fingerprint(primary.data_dir / "db/pvi.sqlite3")
    assert upgraded["schema"] != before["schema"]
    for key in ("assets", "predictions"):
        assert before[key] == upgraded[key]
    acknowledged = apply_note(primary)

    copy = primary.model_copy(update={"data_dir": folder / "rollback"})
    recovered = service.restore(rollback, copy.data_dir)
    assert fingerprint(copy.data_dir / "db/pvi.sqlite3") == before
    replayed_profile = write_profile(copy, folder / "replay.toml")
    _, second_s = migrate(replayed_profile)
    assert apply_note(copy) == acknowledged
    assert fingerprint(copy.data_dir / "db/pvi.sqlite3") == upgraded
    report = {
        "before": before,
        "upgraded": upgraded,
        "restored_files": restored["file_count"],
        "rollback_files": recovered["file_count"],
        "migration_and_backup_s": [first_s, second_s],
        "rollback_and_replay_verified": True,
    }
    (folder / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    trial(args.backup.resolve(), args.config.resolve(), args.folder.resolve())
