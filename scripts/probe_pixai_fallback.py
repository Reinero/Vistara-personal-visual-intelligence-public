"""Real PixAI service with one synthetic resource fault at the adapter boundary."""

import argparse
import json
import os
import shutil
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import (
    TERMINAL,
    job,
    json_lines,
    phases,
    predict,
    publish,
    read_load,
    request_metrics,
    resources,
    service,
    summarize_requests,
    wait_for,
)
from scripts.tagger_probe_support import atomic_report


def run(manifest, fixture, output):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "fault": "injected GPU resource error before second inference"}
    try:
        report["background_gpu_mib"] = gpu_mib()
        if report["background_gpu_mib"] > 2048:
            raise RuntimeError("GPU background exceeds frozen start budget")
        frozen = json.loads((fixture / "dual-report.json").read_text(encoding="utf-8"))["samples"]
        if len(frozen) != 24:
            raise RuntimeError("expected the exact 24-image preflight fixture")
        report["manifest_sha256"] = file_hash(manifest)
        source = output / "samples"
        source.mkdir()
        for name, expected in frozen.items():
            shutil.copyfile(fixture / "samples" / name, source / name)
            if file_hash(source / name) != expected["sha256"]:
                raise RuntimeError("fixture hash mismatch")
        with service(output, manifest, frozen, source, "pixai", device_policy="AUTO", inject_after_gpu=1) as (
            settings,
            client,
            assets,
            jid,
            profile,
            health,
            trace,
        ):
            ended = Event()
            pointer = [jid]
            epoch = time.monotonic() + 0.5
            with ThreadPoolExecutor(2) as pool:
                readers = [
                    pool.submit(read_load, settings, output, pointer, assets, ended, epoch, i)
                    for i in range(2)
                ]
                try:
                    submitted = predict(client, profile, assets)
                    pointer[0] = submitted["job_id"]
                    terminal = wait_for(
                        lambda: job(client, pointer[0]),
                        lambda x: x["state"] in TERMINAL,
                        timeout=760,
                        health=health,
                    )
                    prediction_end = time.monotonic()
                    report.update(prediction=terminal, run_id=submitted["run_id"])
                    if terminal["state"] != "SUCCEEDED":
                        raise RuntimeError("prediction failed: " + str(terminal.get("error")))
                    publication = publish(client, profile, assets)
                    pointer[0] = publication["job_id"]
                    completed = wait_for(
                        lambda: job(client, pointer[0]), lambda x: x["state"] in TERMINAL, health=health
                    )
                    if (
                        completed["state"] != "SUCCEEDED"
                        or not client.call("projection_readiness")["current"]
                    ):
                        raise RuntimeError("mixed-device publication failed")
                    report["publication_job"] = completed["job_id"]
                finally:
                    ended.set()
                    for reader in readers:
                        reader.result()
        events = phases(trace)
        injected = [when for when, name in events if name == "injected_gpu_exhaustion"]
        intervals = list(
            zip(
                (when for when, name in events if name == "cpu_start"),
                (when for when, name in events if name == "cpu_end"),
                strict=True,
            )
        )
        report["cpu_seconds"] = prediction_end - injected[0]
        report["max_cpu_image_seconds"] = max(b - a for a, b in intervals)
        rows = [row for i in range(2) for row in json_lines(output / f"requests-{i}.jsonl")]
        report["busy"] = summarize_requests([request_metrics(rows, injected[0], prediction_end)], 100)
        report["resource"] = resources(output, "pixai")
        with closing(sqlite3.connect((output / "data/db/pvi.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            report["predictions_by_device"] = dict(
                db.execute(
                    """SELECT json_extract(e.recipe_json,'$.device'),count(*)
                FROM tag_run_prediction_refs r JOIN tag_prediction_artifacts p USING(prediction_id)
                JOIN tag_execution_recipes e USING(execution_recipe_id) WHERE r.run_id=? GROUP BY 1""",
                    (report["run_id"],),
                )
            )
        report["sample_identity_preserved"] = all(
            file_hash(source / name) == spec["sha256"] for name, spec in frozen.items()
        )
        passed = all(
            (
                len(injected) == 1,
                len(intervals) == 23,
                report["predictions_by_device"] == {"cpu": 23, "cuda:0": 1},
                report["cpu_seconds"] <= 720,
                report["max_cpu_image_seconds"] <= 30,
                report["busy"]["pass"],
                report["resource"]["pass"],
                report["sample_identity_preserved"],
            )
        )
        report["status"] = "PASS" if passed else "NOT_ACCEPTED"
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc), error_code=getattr(exc, "code", None))
        raise
    finally:
        atomic_report(output / "pixai-fallback-report.json", report)
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("manifest", "fixture", "output"):
        parser.add_argument(f"--{flag}", type=lambda v: Path(os.path.abspath(v)), required=True)
    args = parser.parse_args()
    raise SystemExit(0 if run(args.manifest, args.fixture, args.output) else 1)
