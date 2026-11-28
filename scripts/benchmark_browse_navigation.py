"""Frozen B3a metadata benchmark; no original files, decoding or model claims."""

import argparse
import json
import math
import platform
import sys
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.api.app import create_app

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_manual_album_capacity import seed_full_album  # noqa: E402


def measure(count, samples):
    with tempfile.TemporaryDirectory(prefix="pvi-b3a-metadata-") as tmp:
        root = Path(tmp)
        c = build(Settings(data_dir=root / "data", modules={"collections": True}), initialize=True)
        try:
            with TestClient(create_app(c, "bench")) as api:
                api.headers["Authorization"] = "Bearer bench"
                album = seed_full_album(c, api, root, count=count)
                revision = api.get("/api/manual-albums/" + album["album_id"]).json()["revision"]
                routes = {
                    "catalog": {"kind": "CATALOG", "filters": {"formats": ["PNG"]}},
                    "manual": {
                        "kind": "MANUAL_ALBUM",
                        "album_id": album["album_id"],
                        "expected_album_revision": revision,
                        "visibility": "VISIBLE",
                    },
                }
                output = {}
                for name, origin in routes.items():
                    values = []
                    for _ in range(samples):
                        start = time.perf_counter()
                        r = api.post(
                            "/api/browse/navigation",
                            json={
                                "version": 1,
                                "action": "OPEN",
                                "origin": origin,
                                "current_asset_id": f"bench-asset-{count // 2:05d}",
                            },
                        )
                        values.append((time.perf_counter() - start) * 1000)
                        assert r.status_code == 200, r.text
                        assert r.json()["total_count"] == count
                    output[name] = {
                        "samples_ms": values,
                        "p95_ms": sorted(values)[math.ceil(samples * 0.95) - 1],
                    }
                    output[name]["passed"] = output[name]["p95_ms"] <= 3000
                return {"count": count, "routes": output}
        finally:
            c.store.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--counts", type=int, nargs="+", default=[21, 201, 1000, 10000])
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    result = {
        "scope": "in-process ASGI synthetic metadata, idle; no decode/GPU/busy-load claims",
        "budget_ms": 3000,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cases": [measure(n, args.samples) for n in args.counts],
    }
    Path(args.output).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(
        json.dumps(
            [
                {"count": c["count"], "p95": {k: v["p95_ms"] for k, v in c["routes"].items()}}
                for c in result["cases"]
            ]
        )
    )
