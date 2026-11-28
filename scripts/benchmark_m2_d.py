"""Synthetic-only M2-D capacity ladder; creates its own temporary library."""

import argparse
import io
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
from scripts.acceptance_evidence import source_snapshot
from scripts.synthetic_encoder import SyntheticEncoder
from scripts.synthetic_tagger import register_synthetic_tagger
from services.api.app import create_app
from services.worker.main import run_worker


class LadderTagger:
    def __init__(self, manifest):
        self.count = manifest["output_dimension"]

    def predict(self, raw):
        with Image.open(io.BytesIO(raw)) as image:
            rgb = image.convert("RGB").getpixel((0, 0))
        identity = rgb[0] + 256 * rgb[1]
        return [0.2, 0.9 if identity % 2 else 0.1] + [
            0.85 if (identity + i) % 16 == 0 else 0.1 for i in range(2, self.count)
        ]


def response_problem(status, payload):
    if status != 200:
        return payload.get("error", {}).get("code", str(status))
    if payload.get("count_status") == "UNAVAILABLE":
        return payload.get("reason_code") or "COUNT_UNAVAILABLE"
    return None


def evaluate_fixture_gate(report):
    """Fail closed on incomplete measurements, availability failures, or unproven busy load."""
    expected = {
        f"{load}/{mode}"
        for load in ("idle", "busy")
        for mode in ("tags", "hybrid", "album_items", "album_preview")
    }
    results = report["results"]
    return (
        set(results) == expected
        and not report["worker_errors"]
        and set(report.get("worker_unique_queued_job_ids", []))
        == set(report.get("worker_successful_job_ids", []))
        and all(
            row["successes"] == 100
            and row["p95_ms"] is not None
            and 0 <= row["p95_ms"] <= 3000
            and not row["availability_errors"]
            and (
                not key.startswith("busy/")
                or bool(
                    set(row.get("observed_running_job_ids", []))
                    & set(report.get("worker_successful_job_ids", []))
                )
            )
            for key, row in results.items()
        )
    )


def observe_running_job(container, job_id):
    if job_id is None:
        return None
    with container.store.read() as tx:
        return job_id if container.jobs.get(tx, job_id)["state"] == "RUNNING" else None


def require_fresh_queued_job(container, job_id, seen):
    """Idempotent replay of an old job is not new background load."""
    with container.store.read() as tx:
        state = container.jobs.get(tx, job_id)["state"]
    if job_id in seen or state != "QUEUED":
        raise RuntimeError(f"Synthetic background job is not fresh QUEUED work: {state}")
    seen.add(job_id)


def require_job_success(container, job_id):
    # run_worker intentionally catches handler exceptions; returning is not evidence of success.
    with container.store.read() as tx:
        state = container.jobs.get(tx, job_id)["state"]
    if state != "SUCCEEDED":
        raise RuntimeError(f"Synthetic background prediction ended in {state}")


def main(asset_count, label_count, album_count, event_count):
    measured_source = source_snapshot()["sha256"]
    root = Path(tempfile.mkdtemp(prefix="pvi-m2-d-benchmark-"))
    source = root / "synthetic"
    source.mkdir()
    for i in range(asset_count):
        Image.new("RGB", (48, 48), (i % 256, i // 256, 90)).save(source / f"{i}.png")
    c = build(
        Settings(
            data_dir=root / "data",
            modules={"vision": True, "taxonomy": True, "vision_tagger": True, "collections": True},
            encoder={"weights_path": str(root / "encoder"), "experimental": True},
        ),
        initialize=True,
        encoder_factory=SyntheticEncoder,
        tagger_factory=LadderTagger,
    )
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(source), "synthetic benchmark")
        scan = c.workflows.queue(tx, lib["library_id"])
    run_worker(c, once=True)
    with c.store.read() as tx:
        generation = c.jobs.get(tx, scan["job_id"])["checkpoint"]["generation_id"]
    c.search.activate(generation, 0)
    model, _, _ = register_synthetic_tagger(c, root, label_count)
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

        def queue_prediction(profile_id=None):
            profile_id = profile_id or profile["profile_id"]
            selection = c.tagging.preview(
                {
                    "profile_id": profile_id,
                    "library_scope": {"mode": "ALL_ENABLED", "ids": []},
                    "include_hidden": False,
                }
            )
            with c.store.write() as tx:
                return c.tagging.queue(
                    tx,
                    "workflows.tags.predict",
                    {
                        "profile_id": profile_id,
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
        # Independent human facts create narrow matches and a larger event history.
        concept = post(
            "/api/tags/concepts",
            {"canonical_name": "synthetic narrow", "slug": "narrow", "type": "general"},
            201,
        )
        rows = c.search.all_assets()[0]
        correction_items = [
            {
                "asset_id": rows[i % len(rows)]["asset_id"],
                "target_key": {"concept_id": concept["concept_id"]},
                "action": "ADD_CONFIRMED",
                "expected_target_revision": i // len(rows),
            }
            for i in range(event_count)
        ]
        for offset in range(0, len(correction_items), 200):
            post("/api/tags/corrections/batch", {"items": correction_items[offset : offset + 200]})
        while True:
            with c.store.read() as tx:
                pending = any(
                    j["state"] in {"QUEUED", "RUNNING"} for j in c.jobs.list(tx, limit=200)["items"]
                )
            if not pending:
                break
            run_worker(c, once=True)
        queries = [
            "raw_tag:test_shape",
            "NOT raw_tag:blue_sky",
            "raw_tag:blue_sky",
            "raw_tag:test_shape AND NOT raw_tag:blue_sky",
            "raw_tag:blue_sky OR raw_tag:test_shape",
            "canonical:narrow",
        ]
        albums = []
        for i in range(album_count):
            q = queries[i % len(queries)]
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
        cardinalities = {
            q: post(
                "/api/search/tags",
                {"tag_query": q, "query_schema_version": 2, "label_scope": "EFFECTIVE", "top_k": 20},
            )["count"]
            for q in queries
        }
        stop = threading.Event()
        sample_stop = threading.Event()
        samples = []

        def sample_memory():
            process = psutil.Process()
            while not sample_stop.wait(0.02):
                samples.append(process.memory_info().rss)

        memory_thread = threading.Thread(target=sample_memory, daemon=True)
        memory_thread.start()
        worker_errors = []
        jobs = [0]
        busy_job_ids = set()
        successful_job_ids = set()
        current_job = [None]

        def busy():
            while not stop.is_set():
                try:
                    # input_hash deduplicates a repeated profile/asset selection even after success.
                    # A new inactive profile makes each task real work while reusing immutable outputs.
                    with c.store.write() as tx:
                        draft = c.tags.create_profile(
                            tx,
                            {
                                "tagger_fingerprint": model["fingerprint"],
                                "vocabulary_pack_version": "synthetic-v1",
                                "policy": profile["policy"],
                            },
                            c.taggers.manifest(tx, model["fingerprint"]),
                        )
                    queued = queue_prediction(draft["profile_id"])
                    require_fresh_queued_job(c, queued["job_id"], busy_job_ids)
                    current_job[0] = queued["job_id"]
                    run_worker(c, once=True)
                    require_job_success(c, queued["job_id"])
                    successful_job_ids.add(queued["job_id"])
                    current_job[0] = None
                    jobs[0] += 1
                except Exception as error:
                    worker_errors.append(type(error).__name__)
                    stop.set()

        report = {
            "synthetic": True,
            "source_sha256": measured_source,
            "sampling_basis": "100 measured successes per mode, pooled across rotating queries after 30 successful warmups",
            "benchmark_schema_version": 4,
            "busy_load": "fresh cached prediction tasks sampled RUNNING after measured requests and verified SUCCEEDED at shutdown; not real model inference",
            "assets": asset_count,
            "labels_per_model": label_count,
            "album_count": album_count,
            "correction_event_count": event_count,
            "queries": queries,
            "query_match_counts": cardinalities,
            "warmup": 30,
            "successful_requests": 100,
            "top_k": 20,
            "memory_sampling": "process RSS after each request; not a strict peak monitor",
            "rss_sampling_scope": "query warmup and measurement only; excludes initial ingestion/inference",
            "album_preview_timing": "includes normalization request and synthetic preview cache cleanup",
            "transport": "FastAPI TestClient; includes parsing/filtering/ranking/serialization, excludes network and image transfer",
            "results": {},
            "max_sampled_rss_bytes": 0,
        }
        for load in ("idle", "busy"):
            thread = threading.Thread(target=busy, daemon=True) if load == "busy" else None
            if thread:
                thread.start()
            try:
                for mode in ("tags", "hybrid", "album_items", "album_preview"):
                    mode_start_jobs = jobs[0]
                    observed_running = set()
                    times = []
                    errors = {}
                    successes = 0
                    for attempt in range(1000):
                        if thread and worker_errors:
                            break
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
                        problem = response_problem(response.status_code, response.json())
                        if problem:
                            errors[problem] = errors.get(problem, 0) + 1
                            continue
                        successes += 1
                        if successes > 30:
                            times.append(elapsed)
                            observed = observe_running_job(c, current_job[0]) if thread else None
                            if observed:
                                observed_running.add(observed)
                        if len(times) == 100:
                            break
                    sorted_times = sorted(times)
                    report["results"][load + "/" + mode] = {
                        "successes": len(times),
                        "attempts_including_warmup": attempt + 1,
                        "worker_jobs_completed_during_mode": jobs[0] - mode_start_jobs,
                        "observed_running_job_ids": sorted(observed_running),
                        "p95_ms": round(sorted_times[int((len(times) - 1) * 0.95)], 2) if times else None,
                        "max_ms": round(max(times), 2) if times else None,
                        "availability_errors": errors,
                    }
            finally:
                if thread:
                    stop.set()
                    thread.join(timeout=30)
                    if thread.is_alive():
                        # Do not continue with a report or dispose a database still used by the worker.
                        raise RuntimeError("Synthetic busy worker did not stop within 30 seconds")
        sample_stop.set()
        memory_thread.join()
        report["sampled_peak_rss_bytes_20ms"] = max(samples, default=0)
        report["rss_samples"] = len(samples)
        report["worker_jobs_completed"] = jobs[0]
        report["worker_unique_queued_job_ids"] = sorted(busy_job_ids)
        report["worker_successful_job_ids"] = sorted(successful_job_ids)
        for row in report["results"].values():
            row["verified_running_successful_job_ids"] = sorted(
                set(row["observed_running_job_ids"]) & successful_job_ids
            )
        report["worker_errors"] = worker_errors
        report["physical_memory_bytes"] = psutil.virtual_memory().total
        if source_snapshot()["sha256"] != measured_source:
            raise RuntimeError("Source changed during benchmark; discard this measurement")
        report["within_3s_for_this_fixture_only"] = evaluate_fixture_gate(report)
        print(
            json.dumps(
                {
                    "assets": asset_count,
                    "labels": label_count,
                    "gate": report["within_3s_for_this_fixture_only"],
                    "results": report["results"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        Path(f"docs/reports/M2-D-performance-{asset_count}-{label_count}.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    c.store.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Creates synthetic temporary images only; no input-library argument"
    )
    parser.add_argument("--case", type=int, choices=[0, 1, 2], required=True)
    args = parser.parse_args()
    main(*[(128, 2, 6, 8), (512, 32, 24, 64), (1024, 128, 48, 256)][args.case])
