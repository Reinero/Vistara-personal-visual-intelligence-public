"""Exercise formal Home catalog pages with synthetic metadata and an ID-order oracle."""

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from PIL import Image
from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import APIConfig, Settings, load_settings
from services.desktop.runtime_controller import RuntimeController, write_profile

PAGE = 42
STAMP = "2026-01-28T00:00:00+00:00"


def asset_id(index):
    return "00000000-0000-0000-0000-" + f"{index:012x}"


def fixture(folder, count, port, skew=False):
    minimum = 8 * 1024**3 + count * 8192
    if shutil.disk_usage(folder.parent).free < minimum:
        raise ValueError(f"Catalog fixture requires at least {minimum} B free")
    folder.mkdir()
    originals = folder / "originals"
    originals.mkdir()
    if skew:
        for name in ("large", "small"):
            (originals / name).mkdir()
    settings = Settings(data_dir=folder / "data", api=APIConfig(port=port))
    c = build(settings, initialize=True)
    with c.store.write() as tx:
        library = c.assets.register(tx, str(originals), "Capacity")
    last = (count - 1) // PAGE * PAGE
    sentinels = {count, count - PAGE, count - last}
    for start in range(1, count + 2, 4096):
        # The final row is hidden and must never appear despite sorting first.
        batch = []
        for index in range(start, min(count + 2, start + 4096)):
            aid = asset_id(index)
            large = index <= count * 9 // 10 or index > count
            directory = originals / ("large" if large else "small") if skew else originals
            path = directory / f"{aid}.png"
            digest = hashlib.sha256(aid.encode()).hexdigest()
            if index in sentinels:
                Image.new("RGB", (32, 32), (index % 251, 44, 82)).save(path)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            batch.append(
                dict(
                    id=aid,
                    sha=digest,
                    path=path_key(path) if skew else str(path),
                    hidden=int(index > count),
                    library=library["library_id"],
                    stamp=STAMP if not skew or large else "2026-01-27T00:00:00+00:00",
                )
            )
        with c.store.write() as tx:
            tx.connection.execute(
                text(
                    "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) VALUES (:id,:sha,'PNG',32,32,:stamp)"
                ),
                batch,
            )
            tx.connection.execute(
                text("INSERT INTO asset_visibility(asset_id,hidden) VALUES (:id,:hidden)"), batch
            )
            tx.connection.execute(
                text(
                    "INSERT INTO asset_files(file_id,asset_id,library_id,normalized_path,status,size) "
                    "VALUES (:id,:id,:library,:path,'AVAILABLE',256)"
                ),
                batch,
            )
    with c.store.write() as tx:
        c.store.bump(tx)
    c.store.engine.dispose()
    return settings, write_profile(settings, folder / "local.toml")


def query_client(session, count, index, rounds, library=None):
    http = build_opener(HTTPCookieProcessor())
    url = session["url"]
    headers = {"Authorization": "Bearer " + session["token"], "Origin": url}
    with http.open(Request(url + "/ui-session", method="POST", headers=headers), timeout=30):
        pass
    last = (count - 1) // PAGE * PAGE
    offsets = (0, PAGE, min(last, (50_000 // PAGE + 1) * PAGE), last)
    samples = []
    for run in range(rounds):
        if library is None:
            offset = offsets[(run + index) % len(offsets)]
            state = {"tab": "folders"}
            expected_range = range(count, 0, -1)
        else:
            split = count * 9 // 10
            cases = (
                ({"tab": "dates", "start": STAMP, "before": "2026-01-29T00:00:00+00:00",
                  "order": "imported_asc"}, range(1, split + 1)),
                ({"tab": "folders", "library": library, "directory": "large", "recursive": False,
                  "order": "path_desc"}, range(split, 0, -1)),
                ({"tab": "folders", "library": library, "directory": "small",
                  "order": "path_asc"}, range(split + 1, count + 1)),
            )
            item = run + index
            state, expected_range = cases[item % len(cases)]
            last = (len(expected_range) - 1) // PAGE * PAGE
            offset = (0, PAGE, min(last, (50_000 // PAGE + 1) * PAGE), last)[
                (item // len(cases)) % 4
            ]
        query = urlencode({"state": json.dumps({**state, "offset": offset})})
        started = time.perf_counter_ns()
        try:
            with http.open(url + "/api/pvi/library-items?" + query, timeout=30) as response:
                status = response.status
                page = json.load(response)
        except HTTPError as error:
            status, page = error.code, json.load(error)
        except (TimeoutError, URLError) as error:
            status, page = None, {"code": type(error).__name__}
        ids = [item["id"] for item in page.get("items", [])]
        expected = [asset_id(i) for i in expected_range[offset:offset + PAGE]]
        correct = ids == expected and page.get("total_count") == len(expected_range) and page.get("offset") == offset
        samples.append(
            dict(
                client=index,
                offset=offset,
                scope=state.get("directory", state["tab"]) if library is not None else "unfiltered",
                status=status,
                start_ns=started,
                end_ns=time.perf_counter_ns(),
                rows=len(ids),
                correct=correct if status == 200 else None,
                error=page.get("code", page.get("description")) if status != 200 else None,
            )
        )
    return samples


def run(folder, count, port, clients, rounds, reuse, skew=False):
    started = time.perf_counter()
    if reuse:
        profile = folder / "local.toml"
        settings = load_settings(profile)
        if settings.api.port != port:
            settings = settings.model_copy(update={"api": settings.api.model_copy(update={"port": port})})
            profile = write_profile(settings, folder / f"replay-{port}.toml")
    else:
        settings, profile = fixture(folder, count, port, skew)
    library = None
    if skew:
        c = build(settings)
        try:
            with c.store.read() as tx:
                (library,) = c.assets.libraries(tx)
                library = library["library_id"]
        finally:
            c.store.engine.dispose()
    build_s = time.perf_counter() - started
    env = dict(os.environ, LOCALAPPDATA=str(folder / "launcher"))
    runtime = RuntimeController()
    try:
        entry = [
            sys.executable,
            "-c",
            "import runpy,sys,traceback,webbrowser,tkinter.messagebox;webbrowser.open=lambda _:True;"
            "tkinter.messagebox.showerror=lambda title,message:traceback.print_exc();"
            "sys.argv=['.','--config',sys.argv[1]];runpy.run_path('.',run_name='__main__')",
            str(profile),
        ]
        starts = []
        for attempt in range(3):
            start = time.perf_counter()
            opened = subprocess.run(entry, check=False, env=env)
            starts.append({"exit": opened.returncode, "elapsed_s": time.perf_counter() - start})
            if opened.returncode == 0:
                break
            runtime.stop(settings)
            if attempt == 2:
                opened.check_returncode()
            time.sleep(0.5)
        session = json.loads((settings.data_dir / "runtime/session.json").read_text(encoding="utf8"))
        cold = query_client(session, count, 0, 1, library)[0]
        ready_by = time.monotonic() + 30
        while time.monotonic() < ready_by:
            ready = runtime.probe(settings)
            if ready and ready["status"]["worker_online"]:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("Worker did not come online during fixture startup")
        with ThreadPoolExecutor(max_workers=clients) as pool:
            tasks = [pool.submit(query_client, session, count, i, rounds, library) for i in range(clients)]
            samples = [sample for task in tasks for sample in task.result()]
    except BaseException:
        with suppress(PVIError):
            runtime.stop(settings)
        raise
    else:
        runtime.stop(settings)
    successful = [r for r in samples if r["status"] == 200 and r["correct"]]
    latency = sorted((r["end_ns"] - r["start_ns"]) / 1e6 for r in successful)
    report = dict(
        scope="synthetic catalog metadata; formal Home HTTP; no tag projection, writer or browser timings",
        count=count,
        distribution="90/10 dates and folders" if skew else "one date and folder",
        clients=clients,
        build_s=build_s,
        start_attempts=starts,
        cold=cold,
        samples=samples,
        successful=len(successful),
        percentiles_ms={f"p{p}": latency[math.ceil(len(latency) * p / 100) - 1] for p in (50, 95, 99)}
        if latency
        else None,
    )
    with (folder / f"result-{time.time_ns()}.json").open("x", encoding="utf8") as output:
        output.write(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: report[k] for k in ("count", "clients", "successful", "percentiles_ms")}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--count", type=int, choices=(100_000, 500_000, 1_000_000), required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--clients", type=int, default=2, choices=(1, 2, 4))
    parser.add_argument("--rounds", type=int, default=100)
    parser.add_argument("--reuse-fixture", action="store_true")
    parser.add_argument("--skew", action="store_true", help="90/10 date and folder distribution with depth oracles")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    run(args.folder.resolve(), args.count, args.port, args.clients, args.rounds, args.reuse_fixture, args.skew)
