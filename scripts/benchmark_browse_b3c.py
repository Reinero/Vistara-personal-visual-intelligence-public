"""B3c three-origin metadata matrix, idle and real separate-store background scan jobs."""

import json
import math
import platform
import sys
import tempfile
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.api.app import create_app
from services.worker.main import run_worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_manual_album_capacity import seed_full_album  # noqa: E402


def measure(count):
    with tempfile.TemporaryDirectory(prefix="pvi-b3c-scale-") as tmp:
        root = Path(tmp)
        c = build(
            Settings(data_dir=root / "data", modules={"collections": True, "taxonomy": True}), initialize=True
        )
        bg = build(Settings(data_dir=root / "background-data"), initialize=True)
        bgsource = root / "background-source"
        bgsource.mkdir()
        for n in range(8):
            Image.new("RGB", (1024, 768), (n * 20, 40, 80)).save(bgsource / f"{n}.png")
        with bg.store.write() as tx:
            library = bg.assets.register(tx, str(bgsource), "background generated images")
        stop, busy = threading.Event(), threading.Event()
        completed = []
        intervals = []
        errors = []

        def worker():
            while not stop.wait(0.01):
                if busy.is_set():
                    interval = {"start": time.monotonic(), "end": None}
                    intervals.append(interval)
                    try:
                        with bg.store.write() as tx:
                            bg.workflows.queue(tx, library["library_id"], True)
                        run_worker(bg, once=True)
                        completed.append(time.monotonic())
                    except Exception as exc:
                        errors.append(type(exc).__name__)
                    finally:
                        interval["end"] = time.monotonic()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            with TestClient(create_app(c, "bench")) as api:
                api.headers["Authorization"] = "Bearer bench"
                if count:
                    album = seed_full_album(c, api, root, count=count)
                    with c.store.write() as tx:
                        extra = f"bench-asset-{count:05d}"
                        for table in ("asset_files", "asset_visibility", "assets"):
                            tx.connection.execute(
                                text(f"DELETE FROM {table} WHERE asset_id=:i"), {"i": extra}
                            )
                        c.store.bump(tx)
                else:
                    with c.store.write() as tx:
                        album = c.manual_albums.create(tx, {"name": "empty"})
                with c.store.write() as tx:
                    c.tag_governance.create_concept(
                        tx, {"canonical_name": "Absent", "slug": "absent", "type": "general", "aliases": []}
                    )
                    c.tag_projection.rebuild(tx, upgrade=True)
                run_worker(c, once=True)
                expression = api.post("/api/query/normalize", json={"text": "NOT canonical:absent"}).json()[
                    "expression"
                ]
                definition = dict(
                    version=2,
                    name="all confirmed",
                    query_schema_version=3,
                    label_scope="CONFIRMED",
                    prediction_scope=None,
                    filter_expression=expression,
                    library_scope={"mode": "ALL_ENABLED", "ids": []},
                    include_hidden=False,
                    sort="imported_asc",
                )
                preview = c.albums.preview(definition)
                with c.store.write() as tx:
                    smart = c.albums.save(tx, definition, preview["preview_token"])
                revision = api.get("/api/manual-albums/" + album["album_id"]).json()["revision"]
                origins = {
                    "catalog": {"kind": "CATALOG", "filters": {}},
                    "manual": {
                        "kind": "MANUAL_ALBUM",
                        "album_id": album["album_id"],
                        "expected_album_revision": revision,
                        "visibility": "VISIBLE",
                    },
                    "smart": {
                        "kind": "SMART_ALBUM",
                        "album_id": smart["album_id"],
                        "expected_album_revision": smart["revision"],
                    },
                }
                output = []
                for load in ("idle", "background_scan"):
                    if load != "idle":
                        busy.set()
                        deadline = time.monotonic() + 30
                        while not completed and time.monotonic() < deadline:
                            time.sleep(0.01)
                        assert completed
                    for name, origin in origins.items():
                        scan_start = len(completed)
                        route_start = time.monotonic()
                        values = []
                        for _ in range(100):
                            start = time.perf_counter()
                            response = api.post(
                                "/api/browse/navigation",
                                json={
                                    "version": 1,
                                    "action": "OPEN",
                                    "origin": origin,
                                    "current_asset_id": f"bench-asset-{count // 2:05d}",
                                },
                            )
                            values.append((time.perf_counter() - start) * 1000)
                            assert response.status_code == (200 if count else 409), response.text
                            if count:
                                assert response.json()["total_count"] == count
                        p95 = sorted(values)[math.ceil(len(values) * 0.95) - 1]
                        output.append(
                            {
                                "load": load,
                                "origin": name,
                                "samples_ms": values,
                                "p95_ms": p95,
                                "passed": p95 <= 3000,
                                "background_scans_start": scan_start,
                                "background_scans_end": len(completed),
                                "background_overlap": any(
                                    i["start"] < time.monotonic()
                                    and (i["end"] is None or i["end"] >= route_start)
                                    for i in intervals
                                )
                                if load != "idle"
                                else False,
                                "background_errors": list(errors),
                            }
                        )
                return {"count": count, "routes": output, "background_scans": len(completed)}
        finally:
            stop.set()
            thread.join(timeout=30)
            c.store.engine.dispose()
            bg.store.engine.dispose()


if __name__ == "__main__":
    output = Path("docs/reports/M1-B3c-Metadata-Performance.json")
    report = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "budget_ms": 3000,
        "scope": "ASGI metadata only; separate-store real scan jobs contend for CPU/disk, no GPU",
        "cases": [],
    }
    counts = [int(v) for v in sys.argv[1:]] or [0, 1, 21, 201, 1000, 10000]
    if sys.argv[1:] and output.exists():
        report = json.loads(output.read_text(encoding="utf-8"))
        report["cases"] = [case for case in report["cases"] if case["count"] not in counts]
    for count in counts:
        result = measure(count)
        report["cases"].append(result)
        report["cases"].sort(key=lambda case: case["count"])
        output.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(
            count,
            [(r["load"], r["origin"], round(r["p95_ms"], 2), r["passed"]) for r in result["routes"]],
            flush=True,
        )
