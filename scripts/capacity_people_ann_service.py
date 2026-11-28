"""Reopen a synthetic ANN ledger through the shipped desktop and verify HTTP and restore equivalence."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from http.cookiejar import CookieJar
from pathlib import Path
from time import perf_counter
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

from pvi_core.bootstrap.container import maintenance, maintenance_store
from pvi_core.platform.config import load_settings
from scripts.capacity_catalog_bench import asset_id
from services.desktop.runtime_controller import RuntimeController, write_profile


@contextmanager
def desktop_session(run_folder, settings, entry):
    run_folder.mkdir()
    profile = write_profile(settings, run_folder / "local.toml")
    runtime = RuntimeController()
    start = perf_counter()
    try:
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import runpy,sys,tkinter.messagebox,traceback,webbrowser;"
                "webbrowser.open=lambda _:True;tkinter.messagebox.showerror=lambda *_:traceback.print_exc();"
                "entry=sys.argv[1];sys.argv=sys.argv[1:];runpy.run_path(entry,run_name='__main__')",
                entry,
                "--config",
                str(profile),
            ],
            check=True,
            env=dict(os.environ, LOCALAPPDATA=str(run_folder / "launcher")),
        )
        runtime_status = runtime.probe(settings)["status"]
        assert runtime_status["web_client"] == "szurubooru"
        started = perf_counter() - start
        session = json.loads((settings.data_dir / "runtime/session.json").read_bytes())
        base = session["url"]
        opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        headers = {"Origin": base, "Authorization": "Bearer " + session["token"]}
        with opener.open(Request(base + "/ui-session", method="POST", headers=headers), timeout=30):
            pass

        def get(path, **query):
            with opener.open(base + path + "?" + urlencode(query), timeout=45) as response:
                return json.load(response)

        yield get, runtime_status, started
    finally:
        runtime.stop(settings)


def record(run_folder, settings, count, entry):
    with desktop_session(run_folder, settings, entry) as (get, runtime_status, started):
        before = perf_counter()
        first = get("/api/pvi/people")
        first_page_seconds = perf_counter() - before
        assert first["indexed_page"] and len(first["faces"]) == 96
        tail = get("/api/pvi/people", after=count - 25, page_version=first["version"])
        assert len(tail["faces"]) == 24 and tail["next_after"] is None
        assert [row["id"] for row in tail["faces"]] == [
            asset_id(i) + "-1" for i in range(count - 23, count + 1)
        ]
        samples = []
        results = []
        for query in [1, *(count * i // 17 for i in range(1, 17))]:
            started_query = perf_counter()
            try:
                result = get("/api/pvi/people-neighbors", face=asset_id(query) + "-1", limit=32)
            except HTTPError as exc:
                error = json.load(exc)
                samples.append(
                    {
                        "status": exc.code,
                        "seconds": perf_counter() - started_query,
                        "error": error.get("error", {}).get("code"),
                    }
                )
            else:
                assert result["candidate_mode"] == "approximate" and result["delta"] == 0
                results.append((query, result))
                samples.append({"status": 200, "seconds": perf_counter() - started_query})
    return {
        "entry": entry,
        "schema": runtime_status["schema"],
        "launch_seconds": started,
        "first_page_seconds": first_page_seconds,
        "page_sizes": [len(first["faces"]), len(tail["faces"])],
        "samples": samples,
        "candidate_digest": hashlib.sha256(json.dumps(results, sort_keys=True).encode()).hexdigest(),
    }


def run(seed, target, count, restore_target):
    target.mkdir()
    report = target / "result.json"
    settings = load_settings(seed / "local.toml")
    output = {"count": count, "original": record(target / "original", settings, count, ".")}
    report.write_text(json.dumps(output, indent=2) + "\n", encoding="utf8")
    if restore_target:
        service = maintenance()
        store = maintenance_store(settings)
        started = perf_counter()
        try:
            backup = service.backup(store, settings.data_dir, restore_target / "backup")
        finally:
            store.engine.dispose()
        backed_up = perf_counter()
        copy = settings.model_copy(update={"data_dir": restore_target / "data"})
        service.restore(restore_target / "backup", copy.data_dir)
        output["backup"] = {
            "files": backup["file_count"],
            "seconds": backed_up - started,
            "restore_seconds": perf_counter() - backed_up,
        }
        report.write_text(json.dumps(output, indent=2) + "\n", encoding="utf8")
        restored = record(target / "restored", copy, count, "PVI.pyw")
        output["restored"] = restored
        output["identical_successful_candidates"] = restored["candidate_digest"] == output["original"][
            "candidate_digest"
        ] and all(row["status"] == 200 for run in (output["original"], restored) for row in run["samples"])
    report.write_text(json.dumps(output, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--restore-to", type=Path)
    args = parser.parse_args()
    if args.count < 4096:
        parser.error("Use a synthetic IVF ledger with at least 4096 seeded observations")
    run(
        args.seed.resolve(),
        args.target.resolve(),
        args.count,
        args.restore_to.resolve() if args.restore_to else None,
    )
