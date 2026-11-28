"""Replay identical first imports against two frozen Home revisions."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from collections import Counter

from PIL import Image

from pvi_core.platform.config import load_settings
from services.desktop.runtime_controller import RuntimeController, write_profile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def backup(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.with_name(source.name + "-wal").exists():
        raise ValueError("Stop and checkpoint the seed before replay.")
    with sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True) as old, sqlite3.connect(destination) as new:
        old.backup(new)


def visible_assets(database):
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as conn:
        return dict(conn.execute("""
            SELECT DISTINCT a.asset_id, a.sha256
            FROM assets a JOIN asset_visibility v USING(asset_id)
            JOIN asset_files f USING(asset_id) JOIN libraries l USING(library_id)
            WHERE v.hidden=0 AND f.status='AVAILABLE' AND l.enabled=1
        """))


def jobs(database):
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as conn:
        return dict(conn.execute("SELECT job_id, kind FROM jobs"))


def verify_catalog(seed_assets, new_hashes, trial, seed_jobs, ingest_jobs=1):
    assets = visible_assets(trial / "data/db/pvi.sqlite3")
    assert all(assets.get(identity) == sha for identity, sha in seed_assets.items())
    assert {sha for identity, sha in assets.items() if identity not in seed_assets} == new_hashes
    new_jobs = [kind for identity, kind in jobs(trial / "data/db/pvi.sqlite3").items()
                if identity not in seed_jobs]
    assert new_jobs == ["workflows.library_ingest"] * ingest_jobs, new_jobs
    result = trial / "incremental.json"
    evidence = json.loads(result.read_text(encoding="utf8"))
    ids = evidence["recovered"].pop("ids")
    assert set(ids) == set(assets) and len(ids) == len(assets)
    stable_order = "\n".join(assets[identity] for identity in ids)
    evidence["recovered"].update(
        retained=len(seed_assets), genuinely_new=len(new_hashes),
        ordered_hash_sha256=digest(stable_order.encode()), new_job_kinds=new_jobs,
    )
    result.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf8")


def trace_writes(database):
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE lab_writes(kind TEXT, name TEXT, delta INTEGER);
            CREATE TRIGGER lab_file_insert AFTER INSERT ON asset_files BEGIN
                INSERT INTO lab_writes
                SELECT CASE WHEN COUNT(*)=1 THEN 'new_asset' ELSE 'copy' END,NULL,NULL
                FROM asset_files WHERE asset_id=NEW.asset_id;
            END;
            CREATE TRIGGER lab_revision_update AFTER UPDATE ON revisions BEGIN
                INSERT INTO lab_writes VALUES('revision',NEW.name,NEW.value-OLD.value);
            END;
            CREATE TRIGGER lab_revision_insert AFTER INSERT ON revisions BEGIN
                INSERT INTO lab_writes VALUES('revision',NEW.name,NEW.value);
            END;
        """)


def summarize_writes(database):
    with sqlite3.connect(database) as db:
        rows = db.execute("SELECT kind,name,delta FROM lab_writes ORDER BY rowid").fetchall()
    file_changes = Counter()
    revision_deltas = {}
    other_revisions = {}
    scope = "setup"
    for kind, name, delta in rows:
        if kind == "revision":
            if name in {"catalog", "catalog_append"}:
                revision_deltas.setdefault(scope, Counter())[name] += delta
            else:
                other_revisions.setdefault(str(file_changes.total()), Counter())[name] += delta
        else:
            scope = kind
            file_changes[kind] += 1
    return {
        "file_changes": file_changes, "revision_deltas": revision_deltas,
        "other_revisions_after_file_count": other_revisions,
    }


def resume_interrupted(lab, busy_ms):
    repo = Path.cwd()
    trial = lab / "run-0"
    profile = trial / "local.toml"
    settings = load_settings(profile)
    database = settings.data_dir / "db/pvi.sqlite3"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        operation, jid = db.execute(
            "SELECT operation_id, json_extract(result_json,'$.job_id') FROM collection_lifecycle "
            "JOIN jobs ON jobs.job_id=json_extract(result_json,'$.job_id') "
            "WHERE jobs.kind='workflows.library_ingest' AND jobs.state IN ('FAILED','CANCELLED','PARTIAL') "
            "ORDER BY jobs.created_at DESC,jobs.job_id DESC LIMIT 1"
        ).fetchone()
    inputs = json.loads((lab / "manifest.json").read_bytes())["files"]
    new_hashes = {item["sha256"] for item in inputs if item["new"]}
    original = {identity: sha for identity, sha in visible_assets(database).items() if sha not in new_hashes}
    expected = json.loads((trial / "benchmark.json").read_bytes())["baseline_assets"]
    assert len(original) == expected
    seed_jobs = jobs(lab / "snapshot.sqlite3")
    prior_attempts = sum(kind == "workflows.library_ingest" for identity, kind in jobs(database).items()
                         if identity not in seed_jobs)
    previous = trial / f"incremental-before-retry-{prior_attempts}.json"
    with previous.open("xb") as stream:
        stream.write((trial / "incremental.json").read_bytes())
    diagnostic = trial / f"retry-diagnostic-{prior_attempts}"
    diagnostic.mkdir()
    stderr = trial / "retry-worker.stderr"
    (diagnostic / "sitecustomize.py").write_text(
        "import sys\nif 'services.worker.entry' in sys.orig_argv:\n"
        f"    sys.stderr = open({str(stderr)!r}, 'a', encoding='utf8', buffering=1)\n", encoding="utf8",
    )
    env = dict(os.environ, LOCALAPPDATA=str(trial / "launcher-retry"), PYTHONPATH=str(diagnostic))
    source = trial / "source"
    try:
        subprocess.run([
            sys.executable, "-c", "import runpy,sys,webbrowser;webbrowser.open=lambda _:True;"
            "sys.argv=['.','--config',sys.argv[1]];runpy.run_path('.',run_name='__main__')", str(profile),
        ], cwd=source, env=env, check=True)
        subprocess.run(["node", str(repo / "tests/home_snapshot_capacity.cjs"), str(trial), str(lab / "input"),
                        str(busy_ms), jid, operation], check=True)
        verify_catalog(original, new_hashes, trial, seed_jobs, ingest_jobs=prior_attempts + 1)
        subprocess.run([
            sys.executable, "-c", "import runpy,sys,pathlib;runpy.run_path(sys.argv[1])['check'](pathlib.Path(sys.argv[2]))",
            str(repo / "scripts/check_home_snapshot_cli.py"), str(trial),
        ], cwd=repo, env=env, check=True)
    finally:
        RuntimeController().stop(settings)


def run(seed, lab, revisions, start_port, *, view=False, pace=0.0, overlay=False, cli=False, busy_ms=None,
        catalog_count=None, clients=2):
    repo = Path.cwd()
    lab.mkdir(parents=True)
    db = lab / "snapshot.sqlite3"
    backup(seed / "data/db/pvi.sqlite3", db)
    seed_assets = visible_assets(db)
    seed_jobs = jobs(db)
    assert len(seed_assets) == 10001
    baseline_count = catalog_count if catalog_count is not None else len(seed_assets)
    inputs = lab / "input"
    inputs.mkdir()
    duplicate = seed / "originals/00000000-0000-0000-0000-000000000001.png"
    # Check in the input manifest, with the genuine assets interleaved throughout the scan.
    rows = []
    for n in range(600):
        path = inputs / f"{n:04d}.png"
        if n % 5:
            shutil.copyfile(duplicate, path)
        else:
            Image.new("RGB", (32, 29), (n % 256, n // 256, 173)).save(path)
        rows.append(dict(file=path.name, sha256=digest(path.read_bytes()), new=n % 5 == 0))
    (lab / "manifest.json").write_text(json.dumps(dict(snapshot=digest(db.read_bytes()), files=rows), indent=2))
    new_hashes = {row["sha256"] for row in rows if row["new"]}
    assert len(new_hashes) == 120 and not new_hashes.intersection(seed_assets.values())
    assert {row["sha256"] for row in rows if not row["new"]}.issubset(seed_assets.values())
    settings = load_settings(seed / "local.toml")
    for index, revision in enumerate(revisions):
        trial = lab / f"run-{index}"
        source = trial / "source"
        source.mkdir(parents=True)
        archive = trial / "source.zip"
        subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), revision], check=True)
        with zipfile.ZipFile(archive) as package:
            package.extractall(source)
        if overlay:
            for file in (
                "pvi_core/platform/adapters/database.py", "pvi_core/assets/adapters/repository.py",
                "services/api/app.py", "services/api/local_browse.py", "services/api/home_read_view.py",
                "services/webui/client.py", "services/webui/public/js/app.min.js",
            ):
                shutil.copyfile(repo / file, source / file)
        if pace:
            # Pace actual file ingestion before taking each SQLite write lock.
            worker = source / "pvi_core/workflows/ingest.py"
            code = worker.read_text(encoding="utf8")
            line = "                    info = self.assets.inspect(path, root)\n"
            assert code.count(line) == 1
            worker.write_text(code.replace(line, line + f"                    __import__('time').sleep({pace!r})\n"),
                              encoding="utf8")
        profile_settings = settings.model_copy(update={
            "data_dir": trial / "data",
            "api": settings.api.model_copy(update={"port": start_port + index}),
        })
        (trial / "data/db").mkdir(parents=True)
        shutil.copyfile(db, trial / "data/db/pvi.sqlite3")
        if view:
            trace_writes(trial / "data/db/pvi.sqlite3")
        for area in ("tag-predictions", "thumbnails", "config"):
            folder = seed / "data" / area
            if folder.exists():
                shutil.copytree(folder, trial / "data" / area)
        for name in ("fixture.json", "cli-truth.json"):
            shutil.copyfile(seed / name, trial / name)
        profile = write_profile(profile_settings, trial / "local.toml")
        if catalog_count is not None:
            from scripts.capacity_baseline_replay import ensure_current_schema
            from scripts.capacity_tag_formal_replay import append_unknown

            ensure_current_schema(profile)
            append_unknown(profile_settings, trial / "unknown-input-paths", baseline_count - len(seed_assets))
        trial_assets = visible_assets(trial / "data/db/pvi.sqlite3") if catalog_count is not None else seed_assets
        assert len(trial_assets) == baseline_count
        inventory = {"baseline_assets": baseline_count, "new_assets": len(new_hashes)}
        (trial / "benchmark.json").write_text(json.dumps(inventory), encoding="utf8")
        env = dict(os.environ, LOCALAPPDATA=str(trial / "launcher"))
        env.pop("PYTHONPATH", None)
        print("Starting", revision, flush=True)
        try:
            subprocess.run([
                sys.executable, "-c",
                "import runpy,sys,webbrowser;webbrowser.open=lambda _:True;"
                "sys.argv=['.','--config',sys.argv[1]];runpy.run_path('.',run_name='__main__')",
                str(profile),
            ], cwd=source, env=env, check=True)
            library_js = (source / "apps/szuru-preview/pvi_library.js").read_text(encoding="utf8")
            observation_ms = 45_000 if "retryDelays" in library_js else 20_000
            browser_test = "home_snapshot_capacity.cjs" if view else "home_incremental_capacity.cjs"
            subprocess.run([
                "node", str(repo / "tests" / browser_test), str(trial),
                str(inputs), str(busy_ms if busy_ms is not None else 45_000 if pace else 0)
                if view else str(observation_ms),
            ], env={**os.environ, "PVI_CAPACITY_HOME_CLIENTS": str(clients)}, check=True)
            verify_catalog(trial_assets, new_hashes, trial, seed_jobs)
            if view:
                audit = summarize_writes(trial / "data/db/pvi.sqlite3")
                (trial / "revision-trace.json").write_text(json.dumps(audit, indent=2), encoding="utf8")
            if cli:
                verifier = str(repo / "scripts/check_home_snapshot_cli.py")
                subprocess.run([
                    sys.executable, "-c",
                    "import runpy,sys,pathlib;runpy.run_path(sys.argv[1])['check'](pathlib.Path(sys.argv[2]))",
                    verifier, str(trial),
                ], cwd=repo, env=env, check=True)
        finally:
            RuntimeController().stop(profile_settings)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("seed", type=Path)
    parser.add_argument("lab", type=Path)
    parser.add_argument("revisions", nargs="+")
    parser.add_argument("--start-port", type=int, default=48831)
    parser.add_argument("--view", action="store_true")
    parser.add_argument("--pace", type=float, default=0.0)
    parser.add_argument("--overlay", action="store_true", help="For testing current worktree changes only")
    parser.add_argument("--cli", action="store_true", help="Compare all Home pages to formal CLI after import")
    parser.add_argument("--busy-ms", type=int, help="Minimum paced duration for Home view validation")
    parser.add_argument("--catalog-count", type=int, choices=(100_000, 500_000, 1_000_000),
                        help="Extend the official seed with unknown-tag metadata for the current schema")
    parser.add_argument("--resume-failed-import", action="store_true")
    parser.add_argument("--clients", type=int, choices=(2, 4), default=2)
    args = parser.parse_args()
    if args.clients == 4 and (not args.view or (args.busy_ms or 0) < 195_000 or args.resume_failed_import):
        parser.error("Four clients require a fresh --view run with --busy-ms >= 195000")
    if args.resume_failed_import:
        resume_interrupted(args.lab.resolve(), args.busy_ms if args.busy_ms is not None else 195_000)
        raise SystemExit(0)
    run(args.seed.resolve(), args.lab.resolve(), args.revisions, args.start_port,
        view=args.view, pace=args.pace, overlay=args.overlay, cli=args.cli, busy_ms=args.busy_ms,
        catalog_count=args.catalog_count, clients=args.clients)
