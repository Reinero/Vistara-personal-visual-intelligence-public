"""Compare 128 real images to the bytes served by a restored PVI project."""

import argparse
import json
import os
from pathlib import Path
import subprocess

from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.config import load_settings
from scripts.capacity_baseline_replay import ensure_current_schema
from scripts.capacity_people_ann_service import desktop_session
from services.desktop.runtime_controller import write_profile


def run(backup, config, target, port):
    target.mkdir()
    old = load_settings(config)
    settings = old.model_copy(update={
        "data_dir": target / "data",
        "api": old.api.model_copy(update={"port": port}),
    })
    maintenance().restore(backup, settings.data_dir)
    ensure_current_schema(write_profile(settings, target / "local.toml"))
    c = build(settings)
    try:
        with c.store.read() as tx:
            assets = [list(row) for row in tx.connection.execute(text("SELECT asset_id,sha256 FROM assets"))]
    finally:
        c.store.engine.dispose()
    (target / "assets.json").write_text(json.dumps(assets), encoding="utf8")
    repo = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env.setdefault("PVI_PLAYWRIGHT_ROOT", str(repo / "apps/web"))
    with desktop_session(target / "desktop", settings, ".") as (_, status, _):
        assert status["web_client"] == "szurubooru"
        subprocess.run(
            ["node", str(repo / "scripts/capacity_media_formal.cjs"), str(target)], env=env, check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    run(args.backup.resolve(), args.config.resolve(), args.target.resolve(), args.port)
