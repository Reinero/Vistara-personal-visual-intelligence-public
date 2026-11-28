"""Synthetic capacity fixture and staged benchmark for the formal PVI Home."""

import argparse
import hashlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from shutil import copyfile
from uuid import UUID

import psutil
from PIL import Image
from sqlalchemy import text

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import APIConfig, Settings, load_settings
from pvi_core.workflows.browse_tag_masks import VISIBLE_IDS
from scripts.synthetic_tagger import register_synthetic_tagger
from services.desktop.runtime_controller import RuntimeController, write_profile
from services.worker.main import run_worker

TIERS = (1000, 10000, 10001)
# Warm/idle and busy: 100 sequential observations per path. Cold: one first
# observation per path per fresh service. Browser scenarios measured separately.
SAMPLES = 100
DAY = datetime(2026, 1, 28, tzinfo=timezone.utc)


def asset_id(i):
    return str(UUID(int=i))


def fixture(root, count, port, runtime_config=None):
    root.mkdir(parents=True)
    source = root / "originals"
    source.mkdir()
    settings = Settings(
        data_dir=root / "data", api=APIConfig(port=port), modules={"taxonomy": True, "vision_tagger": True}
    )
    if runtime_config:
        settings.model_processes = load_settings(runtime_config).model_processes
    write_profile(settings, root / "local.toml")
    c = build(settings, initialize=True)
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(source), "Capacity")
        rows = []
        for i in range(1, count + 2):
            aid = asset_id(i)
            path = source / (aid + ".png")
            if i in (1, 2, count):
                Image.new("RGB", (24 + i % 10, 33), (i % 251, 0, 85)).save(path)
                sha = hashlib.sha256(path.read_bytes()).hexdigest()
                with Image.open(path) as img:
                    thumb = settings.data_dir / "thumbnails" / (aid + ".jpg")
                    thumb.parent.mkdir(exist_ok=True)
                    img.save(thumb)
                ref = "thumbnails/" + thumb.name
            else:
                sha = hashlib.sha256(aid.encode()).hexdigest()
                ref = None
            rows.append(
                dict(
                    aid=aid,
                    sha=sha,
                    lib=lib["library_id"],
                    path=str(path),
                    hidden=int(i > count),
                    ref=ref,
                    stamp=(DAY - timedelta(seconds=i)).isoformat(),
                )
            )
        tx.connection.execute(
            text(
                "INSERT INTO assets(asset_id,sha256,format,width,height,created_at,thumbnail_ref) VALUES (:aid,:sha,'PNG',24,33,:stamp,:ref)"
            ),
            rows,
        )
        tx.connection.execute(
            text("INSERT INTO asset_visibility(asset_id,hidden) VALUES (:aid,:hidden)"), rows
        )
        tx.connection.execute(
            text(
                "INSERT INTO asset_files(file_id,asset_id,library_id,normalized_path,status,size) VALUES (:aid,:aid,:lib,:path,'AVAILABLE',256)"
            ),
            rows,
        )
        copy = dict(rows[0], path=str(source / "duplicate.png"))
        tx.connection.execute(
            text(
                "INSERT INTO asset_files(file_id,asset_id,library_id,normalized_path,status,size) VALUES ('copy',:aid,:lib,:path,'AVAILABLE',256)"
            ),
            copy,
        )
        busy = root / "scan"
        busy.mkdir()
        for i in range(400):
            copyfile(source / (asset_id(1) + ".png"), busy / f"{i:04}.png")
        scan_lib = c.assets.register(tx, str(busy), "Duplicate scan")
        c.store.bump(tx)
    members = []
    for index, name in enumerate(("SmilingWolf-wd-swinv2-tagger-v3", "pixai-tagger-v1.0")):
        version = "capacity-" + str(index)
        model, _, _ = register_synthetic_tagger(c, root / str(index), tagger_id=name, version=version)
        fp = model["fingerprint"]
        with c.store.write() as tx:
            manifest = c.taggers.manifest(tx, fp)
            profile = c.tags.create_profile(
                tx,
                dict(
                    tagger_fingerprint=fp,
                    vocabulary_pack_version=version,
                    policy=dict(
                        thresholds={"general": 0.5},
                        enabled_categories=["general"],
                        mutual_exclusions=[],
                        margin=0,
                    ),
                ),
                manifest,
            )
            for i, row in enumerate(rows, 1):
                if i % 10 not in (0, 1) and i not in (count, count + 1):
                    continue
                if index and i % 2 == 0:
                    continue
                scores = [0.9 if i == 10001 else 0.1, 0.9 if i % 10 == 1 or i in (count, count + 1) else 0.1]
                output = c.taggers.prepare_output(
                    {"asset_id": row["aid"], "sha256": row["sha"]}, fp, manifest, scores
                )
                saved = c.taggers.save(tx, output)
                c.tags.assignment(
                    tx, profile["profile_id"], row["aid"], "READY", prediction_id=saved["prediction_id"]
                )
            c.store.bump(tx, "prediction")
            members.append(dict(source_id=profile["model_source_id"], profile_id=profile["profile_id"]))
            tx.connection.execute(
                text("INSERT INTO app_state(name,value) VALUES(:key,:value)"),
                dict(
                    key="catalogue_candidate_" + fp + ":0",
                    value=json.dumps({"names": ["边界哨兵"], "revision": 1}, ensure_ascii=False),
                ),
            )
            c.store.bump(tx, "tag_aliases")
    with c.store.write() as tx:
        selected = c.source_sets.create(
            tx, dict(format_version=1, aggregation_version=1, members=members, conflict_groups=[])
        )
        frozen = c.source_sets.freeze(
            tx, selected["source_set_id"], activate=True, required=[], confirm_partial=True
        )
        job = c.source_sets.queue(tx, frozen)
    run_worker(c, once=True)
    with c.store.read() as tx:
        result = c.jobs.get(tx, job["job_id"])
        assert result["state"] == "SUCCEEDED", result
        projection = c.tags.sources.pointer(tx)["projection_id"]
    c.store.engine.dispose()
    (root / "fixture.json").write_text(
        json.dumps(
            dict(
                visible=count,
                projection=projection,
                members=members,
                raw="blue_sky",
                common="test_shape",
                hidden=count + 1,
                scan_library=scan_lib["library_id"],
                samples=SAMPLES,
                cold_samples=1,
                p95_budget_ms=3000,
            )
        ),
        encoding="utf8",
    )


def resources(folder, phase, done):
    samples = []
    session = folder / "data/runtime/session.json"
    while not done.wait(0.5):
        try:
            proc = psutil.Process(json.loads(session.read_text(encoding="utf8"))["pid"])
            samples.append(sum(p.memory_info().rss for p in [proc, *proc.children(recursive=True)]))
        except (OSError, KeyError, ValueError, psutil.Error):
            continue
    if samples:
        db = folder / "data/db/pvi.sqlite3"
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            plan = conn.execute("EXPLAIN QUERY PLAN " + VISIBLE_IDS).fetchall()
        (folder / (phase + "-resources.json")).write_text(
            json.dumps(
                dict(
                    visibility_query_plan=plan,
                    rss_samples=len(samples),
                    peak_sampled_rss=max(samples),
                    data_bytes=sum(p.stat().st_size for p in (folder / "data").rglob("*") if p.is_file()),
                )
            ),
            encoding="utf8",
        )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    p.add_argument("phase", choices=["before", "after"])
    p.add_argument("--samples", type=int, default=SAMPLES)
    p.add_argument("--skip-cli", action="store_true",help="Run the timing stage without the separate exhaustive CLI check")
    p.add_argument("--tier", type=int, choices=TIERS)
    p.add_argument(
        "--runtime-config",
        type=Path,
        help="Optional managed model runtime settings; no model jobs are submitted",
    )
    args = p.parse_args()
    root = args.root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if args.phase == "before":
        metadata = dict(
            head=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            status=subprocess.check_output(["git", "status", "--short"], text=True).splitlines(),
            js_sha=hashlib.sha256(Path("services/webui/public/js/app.min.js").read_bytes()).hexdigest(),
            cpu=os.environ.get("PROCESSOR_IDENTIFIER"),
            machine=platform.platform(),
            python=platform.python_version(),
            sqlite=sqlite3.sqlite_version,
            ram_bytes=psutil.virtual_memory().total,
            samples=args.samples,
            cold_samples=1,
            p95_budget_ms=3000,
        )
        (root / "protocol.json").write_text(json.dumps(metadata, indent=2), encoding="utf8")
    for i, n in enumerate(TIERS):
        if args.tier and n != args.tier:
            continue
        folder = root / str(n)
        if args.phase == "before" and not (folder / "fixture.json").is_file():
            fixture(folder, n, 48770 + i, args.runtime_config)
        config = folder / "local.toml"
        settings = load_settings(config)
        runtime = RuntimeController()
        env = dict(os.environ, LOCALAPPDATA=str(root / "launcher"))
        done = threading.Event()
        monitor = threading.Thread(target=resources, args=(folder, args.phase, done))
        monitor.start()
        try:
            # Same root __main__ and launch profile as desktop. Playwright opens
            # the session link privately, instead of dispatching a second window.
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import runpy,sys,webbrowser;webbrowser.open=lambda _:True;"
                    "sys.argv=['.','--config',sys.argv[1]];runpy.run_path('.',run_name='__main__')",
                    str(config),
                ],
                check=True,
                env=env,
            )
            subprocess.run(
                ["node", "tests/home_tag_capacity.cjs", str(folder), args.phase, str(args.samples)],
                check=True,
            )
            if args.phase == "after" and not args.skip_cli:
                subprocess.run(
                    [sys.executable, "-m", "scripts.check_home_tag_capacity", str(folder)], check=True
                )
        finally:
            done.set()
            monitor.join()
            runtime.stop(settings)


if __name__ == "__main__":
    main()
