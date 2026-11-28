"""Run isolated fixed-device P1 cache and worker residency acceptance."""

import argparse
import hashlib
import json
import shutil
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from pvi_core.platform.adapters.database import Database
from pvi_core.platform.adapters.maintenance import backup
from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import (
    BUDGET,
    json_lines,
    observe_job,
    phases,
    predict,
    resources,
    results,
    service,
    wait_for,
    write,
)
from scripts.tagger_probe_support import atomic_report


def prepare(fixture, output, full):
    all_samples = json.loads((fixture / "samples.json").read_text(encoding="utf-8"))
    if hashlib.sha256(json.dumps(all_samples, sort_keys=True).encode()).hexdigest() != (
        "87312fee5aa3554769a76a65238487ecbca6b16fe3cb9b8be15e743bf4cda628"
    ):
        raise RuntimeError("P0 sample manifest changed")
    ordered = sorted(all_samples.items())
    selected = dict(
        ordered if full else [ordered[group * 16 + index] for group in range(8) for index in range(3)]
    )
    source = output / "samples"
    source.mkdir()
    for name, row in selected.items():
        shutil.copyfile(fixture / "samples" / name, source / name)
        if file_hash(source / name) != row["sha256"]:
            raise RuntimeError("sample bytes changed")
    return source, selected


def predict_exact(client, profile, assets, health):
    accepted = predict(client, profile, assets)
    observed = observe_job(client, accepted["job_id"], health)
    completed = {
        row["asset_id"] for row in results(client, accepted["job_id"]) if row["state"] == "SUCCEEDED"
    }
    if observed["result"]["state"] != "SUCCEEDED" or completed != set(assets):
        raise RuntimeError("prediction did not cover the frozen assets")
    return observed


def assignments(directory, profile):
    db = (directory / "data/db/pvi.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db, uri=True)) as connection:
        return connection.execute(
            """SELECT a.asset_id,a.prediction_id,p.checksum FROM tag_prediction_assignments a
            JOIN tag_prediction_artifacts p USING(prediction_id) WHERE a.profile_id=? AND a.state='READY'
            ORDER BY a.asset_id""",
            (profile["profile_id"],),
        ).fetchall()


def phase_counts(trace):
    return Counter(event for _, event in phases(trace))


def cache_inventory(directory):
    files = list(directory.glob("*.input"))
    index_path = directory / "access.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))["access"]
    count = len(files)
    size = sum(path.stat().st_size for path in files) + index_path.stat().st_size
    ages = [time.time() - index[path.stem] for path in files]
    if set(index) != {path.stem for path in files} or count != 24 or size > 2**30 or max(ages) > 604800:
        raise RuntimeError("P5 cache inventory exceeds or does not meet the planned limits")
    return {"entries": count, "bytes": size, "max_age_seconds": max(ages), "keys": sorted(index)}


def evidence(directory, status):
    events = json_lines(directory / "model-input-events.jsonl")
    if len(events) != 24 or any(event["status"] != status for event in events):
        raise RuntimeError(f"expected exactly 24 P5 {status} events")
    return {event["evidence"]["asset_sha256"]: event["evidence"] for event in events}


def cache(manifest, fixture, output, model, report):
    source, expected = prepare(fixture, output, False)
    report.update(samples=expected, manifest_sha256=file_hash(manifest))
    seeded = output / "seed"
    seeded.mkdir()
    with service(seeded, manifest, expected, source, model) as (settings, _, assets, job_id, profile, *_):
        pass
    db = Database(settings.data_dir)
    package = output / "pre-prediction-backup"
    try:
        backup(db, settings.data_dir, package)
    finally:
        db.engine.dispose()
    seed = (package, assets, job_id, profile)
    setup = dict(model_inputs_enabled=True, seed=seed)
    cold = output / "cold-and-reuse"
    cold.mkdir()
    if model == "pixai" and gpu_mib() > 2048:
        raise RuntimeError("GPU background exceeds P1 start budget")
    with service(cold, manifest, expected, source, model, **setup) as (_, client, _, _, _, health, trace):
        report["cold"] = predict_exact(client, profile, assets, health)
        cold_ids = assignments(cold, profile)
        cold_counts = phase_counts(trace)
        if len(cold_ids) != 24 or cold_counts["inference_end"] != 24:
            raise RuntimeError("cold run did not execute and save 24 predictions")
        second = write(
            client,
            "create_profile",
            {
                "tagger_fingerprint": profile["fingerprint"],
                "vocabulary_pack_version": profile["vocabulary_version"],
                "policy": {**profile["policy"], "margin": 0.06},
            },
        )
        report["reuse"] = predict_exact(client, second, assets, health)
        reuse_counts = phase_counts(trace)
        if cold_ids != assignments(cold, second) or any(
            cold_counts[event] != reuse_counts[event]
            for event in ("inference_start", "inference_end", "load_start")
        ):
            raise RuntimeError("full-output reuse unexpectedly inferred or changed prediction references")
    storage = cold / "data/model-input-cache"
    report.update(
        cold_refs=cold_ids, cold_inventory=cache_inventory(storage), cold_proof=evidence(cold, "MISS")
    )
    report["cold_resources"] = resources(cold, model)
    warm = output / "restored-input-cache"
    warm.mkdir()
    if model == "pixai" and gpu_mib() > 2048:
        raise RuntimeError("GPU background exceeds P1 start budget")
    with service(warm, manifest, expected, source, model, cache_source=storage, **setup) as active:
        _, client, _, _, _, health, trace = active
        if assignments(warm, profile):
            raise RuntimeError("pre-prediction snapshot contains existing predictions")
        report["warm"] = predict_exact(client, profile, assets, health)
        if phase_counts(trace)["inference_end"] != 24:
            raise RuntimeError("P5 input reuse unexpectedly bypassed real inference")
    report.update(
        warm_inventory=cache_inventory(warm / "data/model-input-cache"), warm_proof=evidence(warm, "HIT")
    )
    report["warm_resources"] = resources(warm, model)
    if report["cold_proof"] != report["warm_proof"] or not all(
        report[key]["pass"] for key in ("cold_resources", "warm_resources")
    ):
        raise RuntimeError("P5 restored cache evidence or resources differ from the gate")


def residency(manifest, fixture, output, report):
    source, expected = prepare(fixture, output, True)
    report.update(samples=expected, manifest_sha256=file_hash(manifest), rounds=[])
    if gpu_mib() > 2048:
        raise RuntimeError("GPU background exceeds P1 start budget")
    with service(output, manifest, expected, source, "pixai", sampler_above_normal=True) as (
        _,
        client,
        assets,
        _,
        profile,
        health,
        trace,
    ):
        pid = int((output / "worker-observer.pid").read_text(encoding="utf-8"))
        for offset in range(0, 120, 24):
            group = assets[offset : offset + 24]
            before = phase_counts(trace)
            observed = predict_exact(client, profile, group, health)
            deadline = time.monotonic() + 10
            wait_for(time.monotonic, lambda now: now >= deadline, timeout=12, health=health)
            delta = phase_counts(trace) - before
            if delta["inference_end"] != 24 or delta["load_end"] != 1 or delta["close_end"] != 1:
                raise RuntimeError(f"unexpected worker activity: {delta}")
            rss = next(
                row for row in reversed(json_lines(output / "rss.jsonl")) if row["time"] >= deadline - 0.25
            )
            worker = next(row for row in rss["processes"] if row[0] == pid)
            gpu = json_lines(output / "gpu.jsonl")[-1]
            if abs(gpu["time"] - rss["time"]) > BUDGET["gpu_gap"]:
                raise RuntimeError("GPU and RSS residency samples are too far apart")
            report["rounds"].append(
                {
                    "prediction": observed,
                    "assets": group,
                    "counts": dict(delta),
                    "worker": worker,
                    "rss_time": rss["time"],
                    "gpu": gpu,
                }
            )
    rows = report["rounds"]
    report["rss_delta_bytes"] = rows[4]["worker"][2] - rows[1]["worker"][2]
    report["resources"] = resources(output, "pixai")
    if (
        len({tuple(row["worker"][:2]) for row in rows}) != 1
        or report["rss_delta_bytes"] > 512 * 2**20
        or not report["resources"]["pass"]
    ):
        raise RuntimeError("fixed PixAI worker residency gate failed")


def run(manifest, fixture, output, mode):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "mode": mode}
    try:
        if mode == "residency":
            residency(manifest, fixture, output, report)
        else:
            cache(manifest, fixture, output, mode, report)
        report["status"] = "PASS"
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc))
        raise
    finally:
        atomic_report(output / "p1-aux.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "fixture", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--mode", choices=("wd", "pixai", "residency"), required=True)
    args = parser.parse_args()
    run(args.manifest.resolve(), args.fixture.resolve(), args.output.resolve(), args.mode)
