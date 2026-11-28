"""Reopen the frozen 10,001-asset fixture and verify its backup in a new directory."""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, suppress
from pathlib import Path
from time import perf_counter

from pvi_core.bootstrap.container import maintenance, maintenance_store
from pvi_core.kernel.types import PVIError
from pvi_core.people.catalog import VISIBLE
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.platform.config import load_settings
from scripts.home_incremental_capacity import backup
from scripts.reopen_home_tag_capacity import verify
from services.desktop.runtime_controller import RuntimeController, write_profile


def ensure_current_schema(profile):
    store = maintenance_store(load_settings(profile))
    try:
        old = store.schema_version() != SCHEMA_HEAD
    finally:
        store.engine.dispose()
    if old:
        subprocess.run(
            [sys.executable, "-m", "services.cli.main", "migrate", "--config", str(profile)], check=True
        )


def offline_recovery(settings, target):
    service = maintenance()
    store = maintenance_store(settings)
    started = perf_counter()
    try:
        backed_up = service.backup(store, settings.data_dir, target / "backup")
    finally:
        store.engine.dispose()
    checkpointed = perf_counter()
    restored = service.restore(target / "backup", target / "offline-restored")
    with closing(sqlite3.connect(target / "offline-restored/db/pvi.sqlite3")) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        visible = db.execute(f"SELECT COUNT(*) FROM ({VISIBLE})").fetchone()[0]
    assert visible == 10_001
    return {
        "backup_files": backed_up["file_count"],
        "restored_files": restored["file_count"],
        "restored_visible_assets": visible,
        "sqlite_quick_check": "ok",
        "backup_s": checkpointed - started,
        "restore_and_check_s": perf_counter() - checkpointed,
    }


def replay(seed, target, port, offline_only):
    settings = load_settings(seed / "local.toml")
    target.mkdir(parents=True)
    snapshot = target / "data/db/pvi.sqlite3"
    backup(settings.data_dir / "db/pvi.sqlite3", snapshot)
    with sqlite3.connect(snapshot) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
    for area in ("tag-predictions", "thumbnails", "config", "ingest-manifests", "embeddings", "indexes"):
        source = settings.data_dir / area
        if source.exists():
            shutil.copytree(source, target / "data" / area)
    for name in ("fixture.json", "cli-truth.json"):
        shutil.copyfile(seed / name, target / name)
    profile = write_profile(
        settings.model_copy(
            update={"data_dir": target / "data", "api": settings.api.model_copy(update={"port": port})}
        ),
        target / "local.toml",
    )
    restored = load_settings(profile)
    ensure_current_schema(profile)
    env = dict(os.environ, LOCALAPPDATA=str(target / "launcher"))
    runtime = RuntimeController()
    timings = offline_recovery(restored, target)
    evidence = target / "timings.json"
    evidence.write_text(json.dumps(timings, indent=2) + "\n", encoding="utf8")
    if offline_only:
        return
    started = perf_counter()
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import runpy,sys,webbrowser;webbrowser.open=lambda _:True;"
                "sys.argv=['.','--config',sys.argv[1]];runpy.run_path('.',run_name='__main__')",
                str(profile),
            ],
            check=True,
            env=env,
        )
        timings["launch_s"] = perf_counter() - started
        subprocess.run([sys.executable, "-m", "scripts.check_home_deep_filter", str(target)], check=True)
        subprocess.run(["node", "tests/home_deep_page.cjs", str(target), "after", "30"], check=True, env=env)
    except BaseException:
        with suppress(PVIError):
            runtime.stop(restored)
        raise
    else:
        runtime.stop(restored)
    timings["total_before_restore_s"] = perf_counter() - started
    started = perf_counter()
    verify(target)
    timings["backup_restore_reopen_s"] = perf_counter() - started
    evidence.write_text(json.dumps(timings, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--port", type=int, default=48879)
    parser.add_argument("--offline-only", action="store_true")
    args = parser.parse_args()
    replay(args.seed.resolve(), args.target.resolve(), args.port, args.offline_only)
