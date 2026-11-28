"""Fresh synthetic metadata only; exercises real HTTP readers and repeated MOVE writes."""

import argparse
import json
import math
import sys
import tempfile
import time
from pathlib import Path

import psutil
from fastapi.testclient import TestClient
from sqlalchemy import text

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import uid
from pvi_core.platform.config import Settings
from services.api.app import create_app

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_manual_album_capacity import seed_full_album  # noqa: E402


def summary(values):
    return {
        "samples": len(values),
        "p95_ms": sorted(values)[math.ceil(len(values) * 0.95) - 1],
        "max_ms": max(values),
    }


def measure(size, samples):
    root = Path(tempfile.mkdtemp(prefix="pvi-b23-metadata-bench-"))
    c = build(Settings(data_dir=root / "data", modules={"collections": True}), initialize=True)

    def no_original(*a, **k):
        raise AssertionError("original access forbidden")

    c.assets.original = no_original
    c.assets.walk = no_original
    try:
        with TestClient(create_app(c, "benchmark-only")) as api:
            api.headers["Authorization"] = "Bearer benchmark-only"
            album = seed_full_album(c, api, root, count=size)
            path = "/api/manual-albums/" + album["album_id"]
            current = api.get(path).json()
            revision = current["revision"]
            with c.store.read() as tx:
                order = [r["asset_id"] for r in c.manual_albums.records.members(tx, album["album_id"])]
                before = c.store.revision(tx, "asset_user")
            reads = []
            moves = []
            failed_early = False
            for n in range(samples):
                start = time.perf_counter()
                response = api.get(path + "/members?limit=50")
                reads.append((time.perf_counter() - start) * 1000)
                assert response.status_code == 200, response.text
                assert [r["asset_id"] for r in response.json()["items"]] == order[:50]
                moving, before_id = order[-1], order[0]
                start = time.perf_counter()
                response = api.post(
                    path + "/move-member",
                    json={"expected_revision": revision, "asset_id": moving, "before_asset_id": before_id},
                    headers={"Idempotency-Key": uid()},
                )
                moves.append((time.perf_counter() - start) * 1000)
                assert response.status_code == 200, response.text
                revision = response.json()["revision"]
                order = [moving] + order[:-1]
                if (n + 1) % 20 == 0:
                    print(json.dumps({"size": size, "samples_completed": n + 1}), flush=True)
                # More than 5% over budget mathematically precludes passing the
                # requested full-sample p95 even if all remaining calls were instant.
                if sum(t > 3000 for t in reads) > samples - math.ceil(samples * 0.95) or sum(
                    t > 2000 for t in moves
                ) > samples - math.ceil(samples * 0.95):
                    failed_early = True
                    break
            with c.store.read() as tx:
                assert [
                    r["asset_id"] for r in c.manual_albums.records.members(tx, album["album_id"])
                ] == order
                assert c.store.revision(tx, "asset_user") == before
                assert (
                    tx.connection.execute(text("SELECT count(*) FROM retrieval_consumptions")).scalar() == 0
                )
            return {
                "members": size,
                "read": summary(reads),
                "move": summary(moves),
                "requested_samples": samples,
                "failed_early": failed_early,
                "passed": not failed_early
                and len(reads) == samples
                and summary(reads)["p95_ms"] <= 3000
                and summary(moves)["p95_ms"] <= 2000,
                "rss_end_mib": psutil.Process().memory_info().rss / 1024**2,
                "order_verified": True,
                "asset_user_unchanged": True,
                "original_reads": 0,
            }
    finally:
        c.store.engine.dispose()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", required=True)
    p.add_argument("--sizes", nargs="+", type=int, default=[100, 1000, 10000])
    p.add_argument("--samples", type=int, default=100)
    args = p.parse_args()
    assert args.samples >= 100
    rows = []
    for size in args.sizes:
        assert 50 <= size <= 10000
        result = measure(size, args.samples)
        rows.append(result)
        print(json.dumps(result), flush=True)
        Path(args.output).write_text(
            json.dumps(
                {
                    "synthetic_only": True,
                    "scope": "HTTP metadata reads and 100 consecutive worst-direction MOVE requests per scale, no real files/models",
                    "measurements": rows,
                    "passed": all(r["passed"] for r in rows),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
