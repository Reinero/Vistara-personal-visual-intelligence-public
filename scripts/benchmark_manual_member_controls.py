"""Repeated manual batch admission/cancellation in fresh validated synthetic stores."""

import argparse
import json
import math
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import uid
from pvi_core.platform.config import Settings
from scripts.benchmark_manual_albums import summary
from services.api.app import create_app
from services.worker.main import run_worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_manual_album_capacity import seed_full_album  # noqa: E402

from pvi_core.platform.adapters.manual_backup import validate_manual_albums  # noqa: E402


def measure(size, samples):
    root = Path(tempfile.mkdtemp(prefix="pvi-b23-control-bench-"))
    c = build(Settings(data_dir=root / "data", modules={"collections": True}), initialize=True)
    try:
        with TestClient(create_app(c, "benchmark-only")) as api:
            api.headers["Authorization"] = "Bearer benchmark-only"
            album = seed_full_album(c, api, root, count=size)
            with c.store.write() as tx:
                for _ in range(100):
                    rows = c.manual_albums.records.members(tx, album["album_id"])
                    c.manual_albums.records.append(
                        tx,
                        album["album_id"],
                        "MOVE",
                        {
                            "action": "MOVE",
                            "asset_id": rows[-1]["asset_id"],
                            "before_asset_id": rows[0]["asset_id"],
                            "old_ordinal": rows[-1]["ordinal"],
                            "old_target_ordinal": rows[0]["ordinal"],
                        },
                    )
            validate_manual_albums(c.store.path)
            current = api.get("/api/manual-albums/" + album["album_id"]).json()
            aid = c.manual_albums.records
            with c.store.read() as tx:
                asset = aid.members(tx, album["album_id"])[0]["asset_id"]
                context = {
                    "expected_store_id": c.store.local_user(tx),
                    "expected_catalog_revision": c.store.revision(tx),
                    "expected_asset_user_revision": c.store.revision(tx, "asset_user"),
                }
            accept_times = []
            cancel_times = []
            failed = False

            def post(path, body):
                response = api.post(path, json=body, headers={"Idempotency-Key": uid()})
                assert response.status_code in (200, 202), response.text
                return response.json()

            for n in range(samples):
                with c.store.write() as tx:
                    selection = c.selections.prepare(
                        tx,
                        {
                            "selection_schema_version": 1,
                            "scope": "EXPLICIT_IDS",
                            "query": BrowseFilters().model_dump(),
                            "asset_ids": [asset],
                            "page_cursor": None,
                            "page_limit": 30,
                            **context,
                        },
                    )
                run_worker(c, once=True)
                selection = api.get("/api/asset-selections/" + selection["selection_id"]).json()
                start = time.perf_counter()
                batch = post(
                    "/api/manual-member-batches",
                    {
                        "member_batch_schema_version": 1,
                        "album_id": album["album_id"],
                        "expected_album_revision": current["revision"],
                        "selection_id": selection["selection_id"],
                        "snapshot_checksum": selection["snapshot_checksum"],
                        "expected_selection_revision": selection["revision"],
                        "operation": "ADD",
                    },
                )
                accept_times.append((time.perf_counter() - start) * 1000)
                start = time.perf_counter()
                final = post(
                    "/api/manual-member-batches/" + batch["batch_id"] + "/cancel",
                    {
                        "expected_revision": batch["revision"],
                        "expected_attempt_id": batch["latest_attempt_id"],
                        "expected_album_revision": current["revision"],
                    },
                )
                cancel_times.append((time.perf_counter() - start) * 1000)
                assert final["state"] == "CANCELLED" and final["counts"]["unprocessed"] == 1
                if (n + 1) % 20 == 0:
                    print(json.dumps({"size": size, "controls_completed": n + 1}), flush=True)
                if sum(v > 2000 for v in accept_times) > samples - math.ceil(samples * 0.95) or sum(
                    v > 2000 for v in cancel_times
                ) > samples - math.ceil(samples * 0.95):
                    failed = True
                    break
            runtime = None
            if not failed:
                initial_context = context
                with c.store.write() as tx:
                    data = {
                        "selection_schema_version": 2,
                        "purpose": "MEMBER_REMOVE",
                        "album_id": album["album_id"],
                        "expected_album_revision": current["revision"],
                        "scope": "ALL_MEMBERS",
                        "visibility": "ALL_IDENTITIES",
                        "asset_ids": [],
                        "page_cursor": None,
                        "page_limit": 50,
                        "expected_store_id": context["expected_store_id"],
                        "expected_catalog_revision": context["expected_catalog_revision"],
                    }
                    selected = c.selections.prepare_member(tx, data)
                run_worker(c, once=True)
                selected = api.get("/api/asset-selections/" + selected["selection_id"]).json()
                removal = post(
                    "/api/manual-member-batches",
                    {
                        "member_batch_schema_version": 1,
                        "album_id": album["album_id"],
                        "expected_album_revision": current["revision"],
                        "selection_id": selected["selection_id"],
                        "snapshot_checksum": selected["snapshot_checksum"],
                        "expected_selection_revision": selected["revision"],
                        "operation": "REMOVE",
                    },
                )
                begin = time.perf_counter()
                worker = threading.Thread(target=run_worker, args=(c,), kwargs={"once": True}, daemon=True)
                worker.start()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    live = api.get("/api/manual-member-batches/" + removal["batch_id"]).json()
                    if live["attempt_progress"]["processed"] > 0:
                        break
                    time.sleep(0.01)
                assert live["state"] == "RUNNING" and live["counts"]["unprocessed"] > 0, live
                tick = time.perf_counter()
                _cancelled = post(
                    "/api/manual-member-batches/" + removal["batch_id"] + "/cancel",
                    {
                        "expected_revision": live["revision"],
                        "expected_attempt_id": live["latest_attempt_id"],
                        "expected_album_revision": live["current_album_revision"],
                    },
                )
                active_cancel_ms = (time.perf_counter() - tick) * 1000
                worker.join(timeout=30)
                assert not worker.is_alive()
                stopped = api.get("/api/manual-member-batches/" + removal["batch_id"]).json()
                assert stopped["state"] == "CANCELLED" and stopped["counts"]["unprocessed"] > 0
                post(
                    "/api/manual-member-batches/" + removal["batch_id"] + "/retry",
                    {
                        "expected_revision": stopped["revision"],
                        "expected_attempt_id": stopped["latest_attempt_id"],
                        "expected_album_revision": stopped["current_album_revision"],
                    },
                )
                run_worker(c, once=True)
                final = api.get("/api/manual-member-batches/" + removal["batch_id"]).json()
                assert final["state"] == "SUCCEEDED" and final["counts"]["success"] == size
                remove_ms = (time.perf_counter() - begin) * 1000
                current = api.get("/api/manual-albums/" + album["album_id"]).json()
                assert current["member_count"] == 0
                with c.store.write() as tx:
                    selection = c.selections.prepare(
                        tx,
                        {
                            "selection_schema_version": 1,
                            "scope": "ALL_MATCHING",
                            "query": BrowseFilters(formats=["PNG"]).model_dump(),
                            "asset_ids": [],
                            "page_cursor": None,
                            "page_limit": 30,
                            **initial_context,
                        },
                    )
                run_worker(c, once=True)
                selection = api.get("/api/asset-selections/" + selection["selection_id"]).json()
                added = post(
                    "/api/manual-member-batches",
                    {
                        "member_batch_schema_version": 1,
                        "album_id": album["album_id"],
                        "expected_album_revision": current["revision"],
                        "selection_id": selection["selection_id"],
                        "snapshot_checksum": selection["snapshot_checksum"],
                        "expected_selection_revision": selection["revision"],
                        "operation": "ADD",
                    },
                )
                tick = time.perf_counter()
                run_worker(c, once=True)
                add_ms = (time.perf_counter() - tick) * 1000
                final = api.get("/api/manual-member-batches/" + added["batch_id"]).json()
                assert final["state"] == "SUCCEEDED" and final["counts"]["success"] == size
                assert api.get("/api/manual-albums/" + album["album_id"]).json()["member_count"] == size
                runtime = {
                    "running_cancel_single_ms": active_cancel_ms,
                    "remove_with_cancel_and_retry_total_ms": remove_ms,
                    "add_single_run_ms": add_ms,
                    "final_member_count": size,
                    "restored_original_count": True,
                }
            return {
                "_data_dir": str(c.settings.data_dir),
                "_album_id": album["album_id"],
                "runtime": runtime,
                "members": size,
                "preexisting_move_events": 100,
                "accept": summary(accept_times),
                "queued_cancel": summary(cancel_times),
                "passed": not failed and len(accept_times) == samples,
                "failed_early": failed,
                "requested_samples": samples,
            }
    finally:
        c.store.engine.dispose()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", required=True)
    p.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 10000])
    p.add_argument("--samples", type=int, default=100)
    args = p.parse_args()
    assert args.samples >= 100
    results = []
    for size in args.sizes:
        row = measure(size, args.samples)
        directory = row.pop("_data_dir")
        identity = row.pop("_album_id")
        code = """import sys,time,json
started=time.perf_counter()
from pathlib import Path
from fastapi.testclient import TestClient
from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.api.app import create_app
c=build(Settings(data_dir=Path(sys.argv[1]),modules={'collections':True}))
try:
 with TestClient(create_app(c,'benchmark-only')) as api:
  tick=time.perf_counter();r=api.get('/api/manual-albums/'+sys.argv[2]+'/members?limit=50',headers={'Authorization':'Bearer benchmark-only'});elapsed=(time.perf_counter()-tick)*1000
  assert r.status_code==200,r.text
  print(json.dumps({'first_read_ms':elapsed,'startup_and_read_ms':(time.perf_counter()-started)*1000,'definition':'fresh Python process, OS file cache not flushed'}))
finally:c.store.engine.dispose()
"""
        if row["passed"]:
            cold = subprocess.run(
                [sys.executable, "-c", code, directory, identity], capture_output=True, text=True, check=True
            )
            row["cold_process"] = json.loads(cold.stdout.strip().splitlines()[-1])
        results.append(row)
        print(json.dumps(row), flush=True)
        Path(args.output).write_text(
            json.dumps(
                {
                    "synthetic_only": True,
                    "scope": "100 real HTTP batch admissions and queued cancellations at each scale after 100 legitimate MOVE v2 events; no original IO",
                    "measurements": results,
                    "passed": all(r["passed"] for r in results),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
