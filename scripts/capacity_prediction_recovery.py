"""Exercise pack activation, V7 backup and loose rollback on an upgraded trial copy."""

import argparse
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from time import perf_counter

from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance, maintenance_store
from pvi_core.kernel.tag_types import checksum
from pvi_core.platform.config import load_settings
from services.desktop.runtime_controller import write_profile


def operation(profile, action):
    started = perf_counter()
    output = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "services.cli.main",
            "artifacts",
            "prediction-storage",
            action,
            "--config",
            str(profile),
        ],
        encoding="utf8",
    )
    result = json.loads(output)
    result.pop("backup")
    result["elapsed_s"] = perf_counter() - started
    return result


def evaluate(settings):
    started = perf_counter()
    c = build(settings)
    try:
        with c.store.read() as tx:
            profiles = tx.connection.execute(
                text("SELECT profile_id FROM tag_prediction_profiles ORDER BY profile_id")
            )
            frozen = [c.tag_projection.freeze(tx, profile_id) for profile_id in profiles.scalars()]
        count = 0
        digests = []
        for projection in frozen:
            policy = projection["profile"]["policy"]
            policy["thresholds"] = {
                category: min(1.0, value + 0.05) for category, value in policy["thresholds"].items()
            }
            result = c.tag_projection.compute(projection, lambda: None)
            digests.append(checksum(result["assets"]))
            count += len(projection["outputs"])
        return {"outputs": count, "raised_threshold_sha256": digests, "elapsed_s": perf_counter() - started}
    finally:
        c.store.engine.dispose()


def backup(settings, destination):
    store = maintenance_store(settings)
    try:
        maintenance().backup(store, settings.data_dir, destination)
    finally:
        store.engine.dispose()


def run(seed, target, resume):
    source = load_settings(seed)
    service = maintenance()
    settings = source.model_copy(update={"data_dir": target / "data"})
    if resume:
        with closing(sqlite3.connect(settings.data_dir / "db/pvi.sqlite3")) as db:
            count = db.execute(
                "SELECT count(*) FROM tag_prediction_artifacts WHERE output_ref LIKE 'tag-predictions/pack-v1/%'"
            ).fetchone()[0]
        pack = {"predictions": count, "elapsed_s": None}
        before = evaluate(source)
    else:
        target.mkdir()
        backup(source, target / "input-backup")
        service.restore(target / "input-backup", settings.data_dir)
        profile = write_profile(settings, target / "pack.toml")
        before = evaluate(settings)
        pack = operation(profile, "pack")
    assert pack["predictions"] > 0
    packed = evaluate(settings)
    packed_backup = target / "v7"
    if not (packed_backup / "manifest.json").is_file():
        if packed_backup.exists():
            packed_backup = target / "v7-verified"
        backup(settings, packed_backup)
    manifest, schema = service.inspect_backup(packed_backup)
    assert manifest["format_version"] == 7
    restored = source.model_copy(update={"data_dir": target / "restored"})
    service.restore(packed_backup, restored.data_dir)
    after = evaluate(restored)
    loose_profile = write_profile(restored, target / "loose.toml")
    unpacked = operation(loose_profile, "unpack")
    assert unpacked["predictions"] == pack["predictions"]
    loose = evaluate(restored)
    for variant in (packed, after, loose):
        assert variant["outputs"] == before["outputs"]
        assert variant["raised_threshold_sha256"] == before["raised_threshold_sha256"]
    report = {
        "schema": schema,
        "backup_version": manifest["format_version"],
        "before": before,
        "packed": packed,
        "restored": after,
        "loose": loose,
        "pack_receipt": pack,
        "unpack_receipt": unpacked,
    }
    (target / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


def compare(seed, target):
    loose = load_settings(seed)
    packed = loose.model_copy(update={"data_dir": target / "data"})
    samples = {name: [] for name in ("loose", "packed")}
    for order in (("loose", "packed"), ("packed", "loose")):
        for name in order:
            samples[name].append(evaluate(loose if name == "loose" else packed))
    reference = samples["loose"][0]
    for results in samples.values():
        for result in results:
            assert result["outputs"] == reference["outputs"]
            assert result["raised_threshold_sha256"] == reference["raised_threshold_sha256"]
    (target / "performance-rerun.json").write_text(json.dumps(samples, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed_config", type=Path)
    parser.add_argument("target", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume", action="store_true", help="Reuse an already packed independent trial")
    mode.add_argument(
        "--compare", action="store_true", help="Time both readers without copying or publishing"
    )
    args = parser.parse_args()
    if args.compare:
        compare(args.seed_config.resolve(), args.target.resolve())
    else:
        run(args.seed_config.resolve(), args.target.resolve(), args.resume)
