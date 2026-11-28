"""B2.1 synthetic metadata/API measurements. Never reads an original image or real model.

Creates fresh temporary stores; fixture records model already-ingested identities, not decode throughput.
"""

import argparse
import hashlib
import json
import math
import platform
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import psutil
from fastapi.testclient import TestClient
from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.bootstrap.container import build
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import uid
from pvi_core.platform.config import Settings
from services.api.app import create_app
from services.worker.main import run_worker


def seed(c, root, count, history):
    source = root / "synthetic-metadata-source"
    source.mkdir()
    with c.store.write() as tx:
        library = c.assets.register(tx, str(source), "synthetic metadata only")
        assets = []
        files = []
        events = []
        for i in range(count):
            aid = f"bench-asset-{i:05d}"
            assets.append({"a": aid, "h": hashlib.sha256(aid.encode()).hexdigest()})
            files.append(
                {
                    "f": f"bench-file-{i}",
                    "l": library["library_id"],
                    "p": path_key(source / f"{i:05d}.png"),
                    "a": aid,
                }
            )
        tx.connection.execute(
            text(
                "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) VALUES(:a,:h,'PNG',64,64,'2026-10-29T00:00:00+00:00')"
            ),
            assets,
        )
        tx.connection.execute(
            text("INSERT INTO asset_visibility(asset_id) VALUES(:a)"), [{"a": r["a"]} for r in assets]
        )
        tx.connection.execute(
            text(
                "INSERT INTO asset_files(file_id,library_id,normalized_path,asset_id,size,mtime_ns,status) VALUES(:f,:l,:p,:a,1024,1793232000000000000,'AVAILABLE')"
            ),
            files,
        )
        for i in range(count):
            previous = None
            for revision in range(1, history + 1):
                event = {
                    "format_version": 1,
                    "event_id": f"bench-event-{i}-{revision}",
                    "asset_id": f"bench-asset-{i:05d}",
                    "revision": revision,
                    "previous_event_id": previous,
                    "kind": "SET",
                    "favorite": bool(revision % 2),
                    "note": "synthetic benchmark note",
                    "created_at": "2026-10-29T00:00:00+00:00",
                }
                events.append(event | {"data": canonical(event), "hash": checksum(event)})
                previous = event["event_id"]
                if len(events) >= 1000:
                    tx.connection.execute(
                        text(
                            "INSERT INTO asset_organization_events VALUES(:event_id,:asset_id,:revision,:previous_event_id,:data,:hash)"
                        ),
                        events,
                    )
                    events = []
        if events:
            tx.connection.execute(
                text(
                    "INSERT INTO asset_organization_events VALUES(:event_id,:asset_id,:revision,:previous_event_id,:data,:hash)"
                ),
                events,
            )
        tx.connection.execute(
            text("UPDATE revisions SET value=:v WHERE name='asset_user'"), {"v": count * history}
        )
        c.store.bump(tx)
    return library


def summary(values):
    ordered = sorted(values)
    return {
        "samples": len(values),
        "p95_ms": ordered[math.ceil(0.95 * len(values)) - 1],
        "max_ms": ordered[-1],
    }


def measure(count, history, repeats):
    root = Path(tempfile.mkdtemp(prefix="pvi-fixed-selection-bench-"))
    c = build(Settings(data_dir=root / "data"), initialize=True)
    peak = [0]
    done = threading.Event()
    process = psutil.Process()

    def sample():
        while not done.wait(0.05):
            peak[0] = max(peak[0], process.memory_info().rss)

    thread = threading.Thread(target=sample, daemon=True)
    thread.start()

    def no_original(*args):
        raise AssertionError("benchmark must not read original images")

    c.assets.original = no_original
    c.assets.walk = no_original
    try:
        seed(c, root, count, history)
        with TestClient(create_app(c, "benchmark-only")) as api:
            api.headers["Authorization"] = "Bearer benchmark-only"

            def read():
                response = api.post("/api/browse/assets", json={"limit": 30})
                assert response.status_code == 200, response.text
                return response.json()

            def write(path, body):
                response = api.post(path, json=body, headers={"Idempotency-Key": uid()})
                assert response.status_code in (200, 202), response.text
                return response.json()

            before = time.perf_counter()
            found = read()
            cold = (time.perf_counter() - before) * 1000
            body = {
                "selection_schema_version": 1,
                "scope": "ALL_MATCHING",
                "query": {},
                "expected_store_id": found["store_id"],
                "expected_catalog_revision": found["catalog"],
                "expected_asset_user_revision": found["asset_user"],
            }
            selection = write("/api/asset-selections", body)
            before = time.perf_counter()
            run_worker(c, once=True)
            build_ms = (time.perf_counter() - before) * 1000
            base = "/api/asset-selections/" + selection["selection_id"]
            ready = api.get(base).json()
            assert ready["state"] == "READY" and ready["item_count"] == count, ready
            latencies = {"browse": [], "snapshot_items": [], "submit": [], "cancel": []}
            for n in range(repeats):
                assert peak[0] < 1024**3, "predeclared 1 GiB process RSS budget exceeded"
                before = time.perf_counter()
                read()
                latencies["browse"].append((time.perf_counter() - before) * 1000)
                before = time.perf_counter()
                items = api.get(base + "/items?limit=50")
                latencies["snapshot_items"].append((time.perf_counter() - before) * 1000)
                assert items.status_code == 200 and all(
                    r["eligibility"] == "AVAILABLE" for r in items.json()["items"]
                )
                before = time.perf_counter()
                queued = write("/api/asset-selections", body)
                latencies["submit"].append((time.perf_counter() - before) * 1000)
                before = time.perf_counter()
                cancelled = write(
                    "/api/asset-selections/" + queued["selection_id"] + "/cancel",
                    {"expected_revision": queued["revision"]},
                )
                latencies["cancel"].append((time.perf_counter() - before) * 1000)
                assert cancelled["state"] == "CANCELLED"
                if (n + 1) % 20 == 0:
                    print(json.dumps({"targets": count, "requests_per_route_completed": n + 1}), flush=True)
            assert api.get(base).json()["snapshot_checksum"] == ready["snapshot_checksum"]
            with c.store.read() as tx:
                assert c.store.revision(tx, "asset_user") == count * history
                assert (
                    tx.connection.execute(text("SELECT count(*) FROM retrieval_consumptions")).scalar() == 0
                )
            report = {
                "targets": count,
                "organization_events": count * history,
                "cold_browse_ms": cold,
                "snapshot_build_ms": build_ms,
                "api": {key: summary(value) for key, value in latencies.items()},
                "peak_rss_mib": peak[0] / 1024**2,
                "snapshot_checksum_stable": True,
                "user_facts_unchanged": True,
                "real_original_reads": 0,
            }
            report["passed"] = (
                build_ms <= 30000
                and all(
                    report["api"][key]["p95_ms"] <= (2000 if key in ("submit", "cancel") else 3000)
                    for key in latencies
                )
                and peak[0] <= 1024**3
            )
            return report
    finally:
        done.set()
        thread.join(timeout=1)
        c.store.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 10000])
    parser.add_argument("--history", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=100)
    args = parser.parse_args()
    if any(not 1 <= n <= 10000 for n in args.sizes) or not 0 <= args.history <= 20 or args.repeats < 1:
        parser.error("invalid synthetic workload bound")
    report = {
        "date": "2026-10-29",
        "synthetic_metadata_only": True,
        "machine": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "logical_cpus": psutil.cpu_count(),
            "ram_gib": psutil.virtual_memory().total / 1024**3,
        },
        "budgets": {
            "warm_read_p95_ms": 3000,
            "submit_cancel_p95_ms": 2000,
            "snapshot_build_single_ms": 30000,
            "process_rss_mib": 1024,
        },
        "limitations": [
            "Generated catalog metadata, no image decode/inference, no original file IO",
            "HTTP API via in-process TestClient, not browser rendering or real busy GPU",
            "Not a whole-product supported-scale acceptance",
        ],
        "cases": [],
    }
    for n in args.sizes:
        result = measure(n, args.history, args.repeats)
        report["cases"].append(result)
        print(json.dumps(result), flush=True)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report["passed"] = all(c["passed"] for c in report["cases"])
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
