"""Prepare independent temporary catalogs for formal-client browser verification."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image
from sqlalchemy import text

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.desktop.runtime_controller import RuntimeController, write_profile
from services.worker.main import run_worker


def fixture(root):
    data = root / "data"
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        api = {"port": port.getsockname()[1]}
    settings = Settings(data_dir=data, api=api, modules={"taxonomy": True, "collections": True})
    c = build(settings, initialize=True)
    a, b, q = root / "P" / "A", root / "P" / "B", root / "Q"
    for folder in (a, b, q):
        folder.mkdir(parents=True)
    for folder, name, color in (
        (a, "exclusive.png", "red"),
        (a, "shared.png", "blue"),
        (b, "b.png", "green"),
    ):
        Image.new("RGB", (64, 64), color).save(folder / name)
    shutil.copyfile(a / "shared.png", q / "shared.png")
    with c.store.write() as tx:
        for folder in (a, b, q):
            collection = c.assets.register(tx, str(folder), folder.name)
            c.workflows.queue(tx, collection["library_id"], catalog_only=True)
    for _ in range(3):
        run_worker(c, once=True)
    with c.store.write() as tx:
        rows = tx.connection.execute(
            text(
                "SELECT asset_id FROM asset_files WHERE library_id="
                "(SELECT library_id FROM libraries WHERE display_name='A') ORDER BY normalized_path"
            )
        ).scalars()
        ids = []
        for position, asset in enumerate(rows):
            face = f"{asset}-1"
            portrait = (a / ("exclusive.png" if position == 0 else "shared.png")).read_bytes()
            tx.connection.execute(text("INSERT INTO people_scans VALUES(:id,'fixture')"), {"id": asset})
            tx.connection.execute(
                text("INSERT INTO people_faces VALUES(:p,:id,:asset,'[0,0,64,64]',:img,x'00')"),
                {"p": position, "id": face, "asset": asset, "img": portrait},
            )
            ids.append(face)
        tx.connection.execute(
            text("UPDATE people_index SET distances=:d,tree='[[0,1,0.25,2]]',density='[-1,-1]'"),
            {"d": bytes.fromhex("000000000000803e0000803e00000000")},
        )
        state = {"groups": {"saved": {"name": "测试双成员组", "items": ids}}, "skipped": []}
        tx.connection.execute(
            text("INSERT INTO people_edits VALUES(1,:state,0)"), {"state": json.dumps(state)}
        )
        disabled = next(row for row in c.assets.libraries(tx) if row["display_name"] == "B")
        c.workflows.set_enabled(tx, disabled["library_id"], False, disabled["revision"])
    Image.new("RGB", (64, 64), "yellow").save(root / "P" / "new.png")
    c.store.engine.dispose()
    config = root / "project.toml"
    write_profile(settings, config)
    return settings, config


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="pvi-collection-ui-") as temp:
        verify(Path(temp), output)


def start(settings, config, folder):
    env = {**os.environ, "LOCALAPPDATA": str(folder / "desktop"), "PVI_CONFIG": str(config)}
    with (folder / "launch.log").open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, ".", "--config", str(config)], env=env, stdout=log, stderr=log
        )
    controller = RuntimeController()
    for _ in range(120):
        if controller.probe(settings):
            return
        if process.poll() not in (None, 0):
            raise RuntimeError(f"{folder.name} launcher exited with {process.returncode}")
        time.sleep(0.25)
    raise RuntimeError(f"{folder.name} launcher did not start in 30 seconds")


def browser(root, output, *args):
    result = subprocess.run(
        ["node", "tests/szuru_collection_lifecycle.cjs", str(root), *args],
        capture_output=True,
        encoding="utf-8",
        timeout=150,
    )
    with (output / "browser.txt").open("a", encoding="utf-8") as evidence:
        evidence.write(result.stdout + result.stderr)
    print(result.stdout + result.stderr, end="")
    result.check_returncode()


def verify(root, output):
    projects = []
    controller = RuntimeController()
    try:
        for kind in ("remove", "takeover"):
            folder = root / kind
            settings, config = fixture(folder)
            (folder / "desktop").mkdir()
            projects.append((settings, config, folder))
            start(settings, config, folder)
        browser(root, output)
        for settings, config, folder in projects:
            controller.stop(settings)
            start(settings, config, folder)
        browser(root, output, "reopen")
    finally:
        for artifact in root.glob("*.png"):
            shutil.copyfile(artifact, output / artifact.name)
        for log in root.glob("*/launch.log"):
            shutil.copyfile(log, output / (log.parent.name + "-launch.log"))
        for settings, _, _ in projects:
            if controller.probe(settings):
                controller.stop(settings)


if __name__ == "__main__":
    main()
