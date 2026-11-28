"""Q1 bounded fresh synthetic metadata performance; no real runtime input accepted."""

import argparse
import hashlib
import json
import subprocess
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
from scripts.benchmark_fixed_selection import seed
from scripts.benchmark_manual_scale import stop_tree
from services.api.app import create_app
from services.worker.main import run_worker

REPO = Path(__file__).resolve().parents[1]


def fingerprints():
    files = [Path(__file__).resolve(), REPO / "scripts/benchmark_fixed_selection.py"]
    for folder in ("pvi_core", "services", "migrations"):
        files.extend((REPO / folder).rglob("*.py"))
    return {p.relative_to(REPO).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)}


def sample(function, budget):
    values = []
    for _ in range(100):
        started = time.perf_counter()
        function()
        values.append((time.perf_counter() - started) * 1000)
    return dict(
        samples=100,
        raw_ms=values,
        p95_ms=sorted(values)[94],
        budget_ms=budget,
        passed=sorted(values)[94] <= budget,
    )


def worker(root, n):
    root = root.resolve()
    assert root.parent == Path(tempfile.gettempdir()).resolve() and root.name.startswith(
        "pvi-q1-performance-"
    )
    assert json.loads((root / "synthetic-only.json").read_text())["assets"] == n and n in (0, 42, 1000)
    assert not (root / "data").exists(), "performance requires a fresh synthetic store"
    c = build(
        Settings(data_dir=root / "data", modules={"taxonomy": True, "collections": True}), initialize=True
    )
    try:
        c.store.begin_epoch()
        if n:
            seed(c, root, n, 0)
            with c.store.write() as tx:
                concept = c.tag_governance.create_concept(
                    tx, dict(canonical_name="合成人工标签", slug="q1_performance", type="general", aliases=[])
                )
                c.tag_governance.correct(
                    tx,
                    dict(
                        asset_id="bench-asset-00000",
                        target_key={"concept_id": concept["concept_id"]},
                        action="ADD_CONFIRMED",
                        expected_target_revision=0,
                    ),
                )

        def forbidden(*a, **k):
            raise AssertionError("Q1 must not read an original, discover files, or load models")

        c.assets.original = forbidden
        c.assets.walk = forbidden
        c.taggers.manifest = forbidden
        routes = {}
        with TestClient(create_app(c, "synthetic-performance")) as api:
            api.headers["Authorization"] = "Bearer synthetic-performance"

            def get():
                r = api.get("/api/tags/projections/readiness")
                assert r.status_code == 200, r.text
                return r.json()

            def body():
                r = get()
                return dict(
                    initialization_schema_version=1,
                    mode="CONFIRMED_ONLY",
                    expected_context=r["context"],
                    context_checksum=r["context_checksum"],
                )

            def post(data, outcome, status):
                r = api.post("/api/tags/projections/rebuild", json=data, headers={"Idempotency-Key": uid()})
                assert r.status_code == status, r.text
                v = r.json()
                assert v["outcome"] == outcome
                return v

            # Cold process result is a single first API read, not OS-cache cold.
            tick = time.perf_counter()
            first = get()
            cold = (time.perf_counter() - tick) * 1000
            assert first["mode"] == "NO_ACTIVE_SOURCE" and first["status"] == "NEEDS_PREPARATION"
            routes["readiness_unprepared"] = sample(get, 3000)
            values = []
            for _ in range(100):
                data = body()
                tick = time.perf_counter()
                result = post(data, "QUEUED", 202)
                values.append((time.perf_counter() - tick) * 1000)
                r = api.post(
                    f"/api/jobs/{result['job_id']}/cancel", json={}, headers={"Idempotency-Key": uid()}
                )
                assert r.status_code == 200 and r.json()["state"] == "CANCELLED"
            routes["submit_QUEUED"] = dict(
                samples=100,
                raw_ms=values,
                p95_ms=sorted(values)[94],
                budget_ms=2000,
                passed=sorted(values)[94] <= 2000,
            )
            data = body()
            accepted = post(data, "QUEUED", 202)
            routes["submit_REUSED"] = sample(lambda: post(data, "REUSED", 200), 2000)
            tick = time.perf_counter()
            run_worker(c, once=True)
            construction = (time.perf_counter() - tick) * 1000
            ready = get()
            assert (
                ready["current"] and ready["projection_format"] == 3 and ready["active_source_set_id"] is None
            )
            bound = api.get(
                "/api/tags/projections/readiness", params={"build_id": accepted["build_id"]}
            ).json()
            assert bound["build"]["is_current"]
            data = body()
            routes["submit_NO_CHANGE"] = sample(lambda: post(data, "NO_CHANGE", 200), 2000)
            routes["readiness_prepared"] = sample(get, 3000)
        with c.store.read() as tx:
            counts = {
                name: tx.connection.execute(text("SELECT count(*) FROM " + name)).scalar_one()
                for name in (
                    "assets",
                    "tagger_manifests",
                    "tag_prediction_profiles",
                    "tag_model_sources",
                    "tag_source_sets",
                )
            }
            assert counts["assets"] == n and all(v == 0 for k, v in counts.items() if k != "assets")
            assert c.store.revision(tx, "prediction") == 0
        return dict(
            assets=n,
            routes=routes,
            cold_first_read_ms=cold,
            construction_ms=construction,
            counts=counts,
            original_access_guard="ENFORCED",
            prediction_revision=0,
            passed=all(v["passed"] for v in routes.values()),
        )
    finally:
        c.store.engine.dispose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", type=int, choices=[0, 42, 1000])
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    if args.worker is not None:
        value = worker(args.root, args.worker)
        (args.root / "result.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return
    source = fingerprints()
    cases = []
    for n in (0, 42, 1000):
        root = Path(tempfile.mkdtemp(prefix="pvi-q1-performance-"))
        (root / "synthetic-only.json").write_text(json.dumps({"assets": n, "synthetic_only": True}))
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "scripts.benchmark_confirmed_initialization",
                "--worker",
                str(n),
                "--root",
                str(root),
            ]
        )
        try:
            process.wait(timeout=600)
        except subprocess.TimeoutExpired:
            stop_tree(psutil.Process(process.pid))
            process.wait(timeout=10)
            raise RuntimeError("Q1 synthetic performance case exceeded 600 seconds") from None
        assert process.returncode == 0, f"case {n} exit {process.returncode}"
        result = json.loads((root / "result.json").read_text(encoding="utf-8"))
        cases.append(result)
        print(
            json.dumps(
                {
                    "assets": n,
                    "passed": result["passed"],
                    "p95": {k: v["p95_ms"] for k, v in result["routes"].items()},
                }
            ),
            flush=True,
        )
    report = dict(
        synthetic_only=True,
        scope="ASGI TestClient metadata only; first read process-cold, not OS-cache-cold; construction separate from submission; no model or original IO",
        cases=cases,
        source_fingerprints=source,
        source_unchanged=source == fingerprints(),
        passed=all(c["passed"] for c in cases) and source == fingerprints(),
    )
    (REPO / "docs/reports/M2-Q1-Synthetic-Performance.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    assert report["passed"]


if __name__ == "__main__":
    main()
