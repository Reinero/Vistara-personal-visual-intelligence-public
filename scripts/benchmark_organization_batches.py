"""B2.2 metadata-only benchmark in fresh temporary stores; no real data-dir option."""

import argparse
import json
import tempfile
import threading
import time
from pathlib import Path

import psutil
from fastapi.testclient import TestClient
from sqlalchemy import text

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import uid
from pvi_core.platform.config import Settings
from scripts.benchmark_fixed_selection import seed, summary
from services.api.app import create_app
from services.worker.main import run_worker


def measure(size, repeats):
    root = Path(tempfile.mkdtemp(prefix="pvi-b22-synthetic-"))
    c = build(Settings(data_dir=root / "data"), initialize=True)

    def forbidden(*a, **k):
        raise AssertionError("original access forbidden")

    c.assets.original = forbidden
    c.assets.walk = forbidden
    seed(c, root, size, 10)
    try:
        with TestClient(create_app(c, "benchmark-only")) as api:
            api.headers["Authorization"] = "Bearer benchmark-only"

            def write(path, body):
                r = api.post(path, json=body, headers={"Idempotency-Key": uid()})
                assert r.status_code in (200, 202), r.text
                return r.json()

            found = api.post("/api/browse/assets", json={}).json()
            selection = write(
                "/api/asset-selections",
                {
                    "scope": "ALL_MATCHING",
                    "query": {},
                    "expected_store_id": found["store_id"],
                    "expected_catalog_revision": found["catalog"],
                    "expected_asset_user_revision": found["asset_user"],
                },
            )
            run_worker(c, once=True)
            selection = api.get("/api/asset-selections/" + selection["selection_id"]).json()
            start = time.perf_counter()
            batch = write(
                "/api/organization-batches",
                {
                    "batch_schema_version": 1,
                    "selection_id": selection["selection_id"],
                    "snapshot_checksum": selection["snapshot_checksum"],
                    "expected_selection_revision": selection["revision"],
                    "command": {"operation": "SET_FAVORITE", "favorite": True, "note": None},
                },
            )
            accept_ms = (time.perf_counter() - start) * 1000
            start = time.perf_counter()
            run_worker(c, once=True)
            apply_ms = (time.perf_counter() - start) * 1000
            path = "/api/organization-batches/" + batch["batch_id"]
            current = api.get(path).json()
            assert current["counts"]["success"] == size, current
            times = []
            for _ in range(repeats):
                start = time.perf_counter()
                response = api.get(path + "/items?limit=50")
                times.append((time.perf_counter() - start) * 1000)
                assert response.status_code == 200 and len(response.json()["items"]) == 50
            start = time.perf_counter()
            write(
                path + "/undo",
                {
                    "expected_revision": current["revision"],
                    "expected_attempt_id": current["latest_attempt_id"],
                },
            )
            undo_submit_ms = (time.perf_counter() - start) * 1000
            start = time.perf_counter()
            run_worker(c, once=True)
            undo_ms = (time.perf_counter() - start) * 1000
            undone = api.get(path).json()
            assert undone["counts"]["success"] == size, undone
            with c.store.read() as tx:
                assert c.store.revision(tx, "asset_user") == size * 12
                assert (
                    tx.connection.execute(text("SELECT count(*) FROM retrieval_consumptions")).scalar() == 0
                )
            assert (
                api.get("/api/asset-selections/" + selection["selection_id"]).json()["snapshot_checksum"]
                == selection["snapshot_checksum"]
            )
            cancel_active_ms = None
            if size == 10000:
                found = api.post("/api/browse/assets", json={}).json()
                second = write(
                    "/api/asset-selections",
                    {
                        "scope": "ALL_MATCHING",
                        "query": {},
                        "expected_store_id": found["store_id"],
                        "expected_catalog_revision": found["catalog"],
                        "expected_asset_user_revision": found["asset_user"],
                    },
                )
                run_worker(c, once=True)
                second = api.get("/api/asset-selections/" + second["selection_id"]).json()
                pending = write(
                    "/api/organization-batches",
                    {
                        "batch_schema_version": 1,
                        "selection_id": second["selection_id"],
                        "snapshot_checksum": second["snapshot_checksum"],
                        "expected_selection_revision": second["revision"],
                        "command": {"operation": "SET_FAVORITE", "favorite": True, "note": None},
                    },
                )
                worker = threading.Thread(target=run_worker, args=(c,), kwargs={"once": True})
                worker.start()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    current = api.get("/api/organization-batches/" + pending["batch_id"]).json()
                    if current["counts"]["success"] > 0:
                        break
                    time.sleep(0.01)
                assert current["state"] == "RUNNING" and current["counts"]["success"] > 0
                start = time.perf_counter()
                write(
                    "/api/organization-batches/" + pending["batch_id"] + "/cancel",
                    {
                        "expected_revision": current["revision"],
                        "expected_attempt_id": current["latest_attempt_id"],
                    },
                )
                cancel_active_ms = (time.perf_counter() - start) * 1000
                worker.join(timeout=30)
                assert not worker.is_alive()
                cancelled = api.get("/api/organization-batches/" + pending["batch_id"]).json()
                assert cancelled["state"] == "CANCELLED" and cancelled["counts"]["unprocessed"] > 0
            return {
                "running_cancel_single_ms": cancel_active_ms,
                "targets": size,
                "initial_events": size * 10,
                "accept_single_ms": accept_ms,
                "undo_submit_single_ms": undo_submit_ms,
                "apply_single_ms": apply_ms,
                "undo_single_ms": undo_ms,
                "items_warm": summary(times),
                "rss_at_end_mib": psutil.Process().memory_info().rss / 1024**2,
                "snapshot_unchanged": True,
                "expected_user_events_verified": True,
                "real_original_reads": 0,
            }
    finally:
        c.store.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--sizes", nargs="+", type=int, default=[100, 1000, 10000])
    parser.add_argument("--repeats", type=int, default=20)
    args = parser.parse_args()
    rows = []
    for size in args.sizes:
        assert 50 <= size <= 10000
        row = measure(size, args.repeats)
        rows.append(row)
        print(json.dumps(row), flush=True)
        Path(args.output).write_text(
            json.dumps(
                {
                    "synthetic_only": True,
                    "scope": "metadata API, one APPLY and UNDO per size; not real image/GPU/GUI capacity",
                    "measurements": rows,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
