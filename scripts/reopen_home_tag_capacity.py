"""Backup/restore capacity fixture, then read its boundary label after a fresh launch."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from pvi_core.bootstrap.container import maintenance, maintenance_store
from pvi_core.platform.config import load_settings
from services.agent.client import AgentClient
from services.desktop.runtime_controller import RuntimeController, write_profile


def verify(folder):
    config = folder / "local.toml"
    settings = load_settings(config)
    root = folder / "restore-check"
    root.mkdir(exist_ok=False)
    store = maintenance_store(settings)
    try:
        maintenance().backup(store, settings.data_dir, root / "backup")
    finally:
        store.engine.dispose()
    restored = settings.model_copy(update={"data_dir": root / "data"})
    maintenance().restore(root / "backup", restored.data_dir)
    profile = write_profile(restored, root / "restore.toml")
    runtime = RuntimeController()
    expected = json.loads((folder / "fixture.json").read_text(encoding="utf8"))
    env = dict(os.environ, LOCALAPPDATA=str(root / "launcher"))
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
        result = AgentClient(restored).call(
            "search",
            body={
                "filter_query": "raw_tag:blue_sky",
                "query_schema_version": 3,
                "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
            },
        )
        assert result["projection_version"] == expected["projection"]
        assert len(result["items"]) == int(expected["visible"] == 10001)
        session = json.loads((restored.data_dir / "runtime/session.json").read_text(encoding="utf8"))
        query = urlencode(dict(projection_id=expected["projection"], source="any", q="边界哨兵"))
        req = Request(
            session["url"] + "/api/browse/tag-index?" + query,
            headers={"Authorization": "Bearer " + session["token"]},
        )
        with urlopen(req, timeout=30) as response:
            index = json.load(response)
        assert sum(row["count"] for row in index["items"]) == int(expected["visible"] == 10001)
        (root / "proof.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf8")
    finally:
        runtime.stop(restored)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("folder", type=Path)
    verify(p.parse_args().folder.resolve())
