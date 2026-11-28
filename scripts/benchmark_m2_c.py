"""Synthetic-only M2-C HTTP latency probe; creates its own temporary library."""

import json
import tempfile
import threading
import time
from pathlib import Path

import psutil
from fastapi.testclient import TestClient
from PIL import Image

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from scripts.synthetic_encoder import SyntheticEncoder
from scripts.synthetic_tagger import SyntheticTagger, register_synthetic_tagger
from services.api.app import create_app
from services.worker.main import run_worker


def main():
    root = Path(tempfile.mkdtemp(prefix="pvi-m2-c-benchmark-"))
    source = root / "synthetic"
    source.mkdir()
    for i in range(128):
        Image.new("RGB", (48, 48), (i, 40, 90)).save(source / f"{i}.png")
    c = build(
        Settings(
            data_dir=root / "data",
            modules={"vision": True, "taxonomy": True, "vision_tagger": True, "collections": True},
            encoder={"weights_path": str(root / "encoder"), "experimental": True},
        ),
        initialize=True,
        encoder_factory=SyntheticEncoder,
        tagger_factory=SyntheticTagger,
    )
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(source), "synthetic benchmark")
        scan = c.workflows.queue(tx, lib["library_id"])
    run_worker(c, once=True)
    with c.store.read() as tx:
        generation = c.jobs.get(tx, scan["job_id"])["checkpoint"]["generation_id"]
    c.search.activate(generation, 0)
    model, _, _ = register_synthetic_tagger(c, root)
    from uuid import uuid4

    with TestClient(create_app(c, "benchmark")) as api:
        api.headers.update({"Authorization": "Bearer benchmark"})

        def post(path, body, status=200):
            r = api.post(path, json=body, headers={"Idempotency-Key": str(uuid4())})
            assert r.status_code == status, (path, r.text)
            return r.json()

        profile = post(
            "/api/tags/prediction-profiles",
            {
                "tagger_fingerprint": model["fingerprint"],
                "vocabulary_pack_version": "synthetic-v1",
                "policy": {
                    "thresholds": {"general": 0.5},
                    "enabled_categories": ["general"],
                    "mutual_exclusions": [],
                    "margin": 0,
                },
            },
            201,
        )

        def queue_prediction():
            selection = c.tagging.preview(
                {
                    "profile_id": profile["profile_id"],
                    "library_scope": {"mode": "ALL_ENABLED", "ids": []},
                    "include_hidden": False,
                }
            )
            with c.store.write() as tx:
                c.tagging.queue(
                    tx,
                    "workflows.tags.predict",
                    {
                        "profile_id": profile["profile_id"],
                        "selection_id": selection["selection_id"],
                        "expected_catalog_revision": selection["catalog_revision"],
                    },
                )

        queue_prediction()
        run_worker(c, once=True)
        selection = post(
            "/api/tags/predictions/preview-selection",
            {"profile_id": profile["profile_id"], "library_scope": {"mode": "ALL_ENABLED", "ids": []}},
        )
        post(
            f"/api/tags/prediction-profiles/{profile['profile_id']}/activate",
            {"selection_id": selection["selection_id"], "expected_activation_revision": 0},
            202,
        )
        run_worker(c, once=True)
        queries = [
            "raw_tag:test_shape",
            "NOT raw_tag:blue_sky",
            "raw_tag:blue_sky",
            "raw_tag:test_shape AND NOT raw_tag:blue_sky",
            "raw_tag:blue_sky OR raw_tag:test_shape",
        ]
        albums = []
        for i, q in enumerate(queries):
            expr = post("/api/query/normalize", {"text": q})["expression"]
            definition = {
                "version": 1,
                "name": f"synthetic-{i}",
                "query_schema_version": 2,
                "label_scope": "EFFECTIVE",
                "filter_expression": expr,
                "library_scope": {"mode": "ALL_ENABLED", "ids": []},
                "include_hidden": False,
                "sort": "imported_desc",
            }
            preview = post("/api/albums/preview", {"definition": definition})
            albums.append(
                post(
                    "/api/albums", {"definition": definition, "preview_token": preview["preview_token"]}, 201
                )["album_id"]
            )
        stop = threading.Event()
        worker_errors = []
        jobs = [0]

        def busy():
            while not stop.is_set():
                try:
                    queue_prediction()
                    run_worker(c, once=True)
                    jobs[0] += 1
                except Exception as error:
                    worker_errors.append(type(error).__name__)
                    stop.set()

        report = {
            "synthetic": True,
            "assets": 128,
            "labels_per_model": 2,
            "queries": queries,
            "warmup": 30,
            "successful_requests": 100,
            "top_k": 20,
            "memory_sampling": "process RSS after each request; not a strict peak monitor",
            "album_preview_timing": "includes normalization request and synthetic preview cache cleanup",
            "transport": "FastAPI TestClient; includes parsing/filtering/ranking/serialization, excludes network and image transfer",
            "results": {},
            "max_sampled_rss_bytes": 0,
        }
        for load in ("idle", "busy"):
            thread = threading.Thread(target=busy) if load == "busy" else None
            if thread:
                thread.start()
            try:
                for mode in ("tags", "hybrid", "album_items", "album_preview"):
                    times = []
                    errors = {}
                    successes = 0
                    for attempt in range(1000):
                        q = queries[attempt % len(queries)]
                        start = time.perf_counter()
                        if mode == "album_items":
                            response = api.get(
                                f"/api/albums/{albums[attempt % len(albums)]}/items", params={"limit": 20}
                            )
                        elif mode == "album_preview":
                            expr = post("/api/query/normalize", {"text": q})["expression"]
                            definition = {
                                "version": 1,
                                "name": "benchmark-preview",
                                "query_schema_version": 2,
                                "label_scope": "EFFECTIVE",
                                "filter_expression": expr,
                                "library_scope": {"mode": "ALL_ENABLED", "ids": []},
                                "include_hidden": False,
                                "sort": "imported_desc",
                            }
                            # Discard synthetic preview cache after each measurement, not production definitions.
                            with c.albums.lock:
                                c.albums.previews.clear()
                            response = api.post("/api/albums/preview", json={"definition": definition})
                        else:
                            body = {"query_schema_version": 2, "label_scope": "EFFECTIVE", "top_k": 20}
                            body.update(
                                {"tag_query": q}
                                if mode == "tags"
                                else {
                                    "text": "synthetic",
                                    "tag_query": "raw_tag:test_shape",
                                    "filter_query": q,
                                }
                            )
                            response = api.post("/api/search/" + mode, json=body)
                        elapsed = (time.perf_counter() - start) * 1000
                        report["max_sampled_rss_bytes"] = max(
                            report["max_sampled_rss_bytes"], psutil.Process().memory_info().rss
                        )
                        if response.status_code != 200:
                            code = response.json().get("error", {}).get("code", str(response.status_code))
                            errors[code] = errors.get(code, 0) + 1
                            continue
                        successes += 1
                        if successes > 30:
                            times.append(elapsed)
                        if len(times) == 100:
                            break
                    sorted_times = sorted(times)
                    report["results"][load + "/" + mode] = {
                        "successes": len(times),
                        "p95_ms": round(sorted_times[int((len(times) - 1) * 0.95)], 2) if times else None,
                        "max_ms": round(max(times), 2) if times else None,
                        "availability_errors": errors,
                    }
            finally:
                if thread:
                    stop.set()
                    thread.join()
        report["worker_jobs_completed"] = jobs[0]
        report["worker_errors"] = worker_errors
        report["physical_memory_bytes"] = psutil.virtual_memory().total
        report["within_3s_for_this_fixture_only"] = all(
            v["successes"] == 100 and v["p95_ms"] <= 3000 for v in report["results"].values()
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        Path("docs/reports/M2-C-synthetic-performance.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    c.store.engine.dispose()


if __name__ == "__main__":
    main()
