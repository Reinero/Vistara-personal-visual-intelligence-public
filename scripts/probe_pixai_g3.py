"""Run bounded native allocator fault acceptance against an isolated PixAI service."""

import argparse
import json
import shutil
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from uuid import uuid4

from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import (
    TERMINAL,
    job,
    json_lines,
    publish,
    read_load,
    request_metrics,
    resources,
    service,
    summarize_requests,
    wait_for,
)
from scripts.tagger_probe_support import atomic_report


def submit(client, output, profile, assets):
    selection = client.call(
        "preview_prediction", body={"profile_id": profile["profile_id"], "asset_ids": assets}
    )
    body = {
        "profile_id": profile["profile_id"],
        "selection_id": selection["selection_id"],
        "expected_catalog_revision": selection["catalog_revision"],
    }
    key = uuid4().hex
    atomic_report(output / "intent.json", {"body": body, "key": key})
    return client.call("predict", body=body, operation_key=key)


def prepare(fixture, output, count):
    frozen = json.loads((fixture / "dual-report.json").read_text(encoding="utf-8"))["samples"]
    if len(frozen) != 24:
        raise RuntimeError("expected the frozen G0 fixture")
    frozen = dict(list(sorted(frozen.items()))[:count])
    source = output / "samples"
    source.mkdir()
    for name, expected in frozen.items():
        shutil.copyfile(fixture / "samples" / name, source / name)
        if file_hash(source / name) != expected["sha256"]:
            raise RuntimeError("fixture hash mismatch")
    return source, frozen


def read_refs(output, run_id):
    path = output / "data/db/pvi.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(
            """SELECT r.asset_id,r.prediction_id,p.checksum,json_extract(e.recipe_json,'$.device')
            FROM tag_run_prediction_refs r JOIN tag_prediction_artifacts p USING(prediction_id)
            JOIN tag_execution_recipes e USING(execution_recipe_id) WHERE r.run_id=? ORDER BY r.asset_id""",
            (run_id,),
        ).fetchall()


def verify_publication(output, job_id, expected_refs, readiness):
    path = output / "data/db/pvi.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT input_json FROM tag_source_builds WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        raise RuntimeError("publication build was not persisted")
    frozen = json.loads(row[0])
    actual = Counter(
        (r["asset_id"], r["prediction_id"], r["checksum"])
        for source in frozen["sources"]
        for r in source["outputs"]
    )
    if (
        not readiness["current"]
        or frozen["source_set_id"] != readiness["active_source_set_id"]
        or actual != Counter(tuple(r[:3]) for r in expected_refs)
    ):
        raise RuntimeError("publication used a different set or prediction reference")
    return {
        "source_set_id": frozen["source_set_id"],
        "projection_id": readiness["projection_id"],
        "verified_reference_count": actual.total(),
    }


def run(manifest, fixture, output, mode):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "mode": mode}
    try:
        report["background_gpu_mib"] = gpu_mib()
        if report["background_gpu_mib"] > 2048:
            raise RuntimeError("GPU background exceeds frozen start budget")
        source, frozen = prepare(fixture, output, 2 if mode in {"O3", "BASELINE"} else 24)
        report.update(manifest_sha256=file_hash(manifest), samples=frozen)
        with service(
            output,
            manifest,
            frozen,
            source,
            "pixai",
            g3_mode=mode,
            device_policy="GPU_ONLY" if mode == "O3" else "AUTO",
        ) as (
            settings,
            client,
            assets,
            jid,
            profile,
            health,
            trace,
        ):
            stop = Event()
            pointer = [jid]
            with ThreadPoolExecutor(2) as pool:
                readers = (
                    [
                        pool.submit(
                            read_load, settings, output, pointer, assets, stop, time.monotonic() + 0.5, i
                        )
                        for i in range(2)
                    ]
                    if len(assets) == 24
                    else []
                )
                try:
                    submitted = submit(client, output, profile, assets)
                    pointer[0] = submitted["job_id"]
                    terminal = wait_for(
                        lambda: job(client, pointer[0]),
                        lambda x: x["state"] in TERMINAL,
                        timeout=760,
                        health=health,
                    )
                    ended = time.monotonic()
                    report.update(prediction=terminal, run_id=submitted["run_id"])
                    print(mode, "prediction", terminal["state"], flush=True)
                    report["references"] = read_refs(output, submitted["run_id"])
                    intent = json.loads((output / "intent.json").read_text(encoding="utf-8"))
                    replay = client.call("predict", body=intent["body"], operation_key=intent["key"])
                    if replay["job_id"] != submitted["job_id"] or replay["run_id"] != submitted["run_id"]:
                        raise RuntimeError("original operation receipt did not replay")
                    if mode == "O3":
                        failed = client.call("job_items", path={"job_id": submitted["job_id"]})["items"]
                        if len(failed) != len(assets) or any(
                            x["error_code"] != "PREDICTOR_RESOURCE_EXHAUSTED" for x in failed
                        ):
                            raise RuntimeError(
                                "GPU_ONLY did not report native resource failure for each item"
                            )
                    if mode != "O3":
                        if terminal["state"] != "SUCCEEDED":
                            raise RuntimeError(f"prediction failed: {terminal.get('error')}")
                        publication = publish(client, profile, assets)
                        pointer[0] = publication["job_id"]
                        final = wait_for(
                            lambda: job(client, pointer[0]), lambda x: x["state"] in TERMINAL, health=health
                        )
                        readiness = client.call("projection_readiness")
                        report["publication"] = {
                            "job": final,
                            "readiness": readiness,
                            "seconds": time.monotonic() - ended,
                        }
                        if final["state"] != "SUCCEEDED" or not readiness["current"]:
                            raise RuntimeError("publication not current")
                        report["publication"]["references"] = verify_publication(
                            output, final["job_id"], report["references"], readiness
                        )
                finally:
                    stop.set()
                    for reader in readers:
                        reader.result()
        native = json_lines(output / "native.jsonl")
        ooms = [event for event in native if event["event"] == "native_oom"]
        report["native_ooms"] = ooms
        report["resources"] = resources(output, "pixai")
        report["sample_identity_preserved"] = all(
            file_hash(source / name) == spec["sha256"] for name, spec in frozen.items()
        )
        devices = [row[3] for row in report["references"]]
        if mode == "BASELINE":
            passed = not ooms and devices == ["cuda:0"] * 2
        elif mode == "O3":
            passed = (
                len(ooms) == len(assets)
                and terminal["state"] == "FAILED"
                and not devices
                and not any(e.get("device") == "cpu" for e in native)
            )
        else:
            start = ooms[0]["ts"]
            # Request scheduling uses monotonic; map the native perf-counter epoch.
            start_mono = time.monotonic() - (time.perf_counter() - start)
            reads = [row for i in range(2) for row in json_lines(output / f"requests-{i}.jsonl")]
            report["busy"] = summarize_requests([request_metrics(reads, start_mono, ended)], 100)
            report["cpu_seconds"] = ended - start_mono
            enters = [x["ts"] for x in native if x["event"] == "infer_enter" and x.get("device") == "cpu"]
            exits = [x["ts"] for x in native if x["event"] == "infer_exit" and x.get("device") == "cpu"]
            report["max_cpu_image_seconds"] = max(b - a for a, b in zip(enters, exits, strict=True))
            expected_gpu = int(mode == "O2")
            actual = terminal["device_execution"]["current"]
            passed = (
                len(ooms) == 1
                and ooms[0]["stage"] == ("LOAD" if mode == "O1" else "INFERENCE")
                and actual["fallback_stage"] == ooms[0]["stage"]
                and actual["device"] == "cpu"
                and len(devices) == 24
                and devices.count("cuda:0") == expected_gpu
                and devices.count("cpu") == 24 - expected_gpu
                and report["cpu_seconds"] <= 720
                and report["max_cpu_image_seconds"] <= 30
                and report["busy"]["pass"]
            )
        report["status"] = (
            "PASS"
            if passed and report["resources"]["pass"] and report["sample_identity_preserved"]
            else "NOT_ACCEPTED"
        )
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc), error_code=getattr(exc, "code", None))
        raise
    finally:
        atomic_report(output / "g3-report.json", report)
    return report["status"] == "PASS"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("manifest", "fixture", "output"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument("--mode", choices=("BASELINE", "O1", "O2", "O3"), required=True)
    args = parser.parse_args()
    raise SystemExit(
        0 if run(args.manifest.resolve(), args.fixture.resolve(), args.output.resolve(), args.mode) else 1
    )
