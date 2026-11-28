"""Collect independent, production-form PixAI predictions for paired device acceptance."""

import argparse
import time
from pathlib import Path

from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import TERMINAL, job, publish, resources, service, wait_for
from scripts.probe_pixai_g3 import prepare, read_refs, submit, verify_publication
from scripts.tagger_probe_support import atomic_report

N1_GPU_LIMIT_MIB = 12 * 1024
LEGACY_POST_COLLECTION_ERROR = "inference count, budget, criteria or sample identity did not hold"


def collect(manifest, fixture, output, policy, criteria):
    output.mkdir(parents=True, exist_ok=False)
    report = {"policy": policy, "status": "RUNNING"}
    try:
        report["criteria_sha256"] = file_hash(criteria)
        report["background_gpu_mib"] = gpu_mib()
        if report["background_gpu_mib"] > 2048:
            raise RuntimeError("GPU background exceeds the 2 GiB start limit")
        source, frozen = prepare(fixture, output, 24)
        report.update(manifest_sha256=file_hash(manifest), samples=frozen)
        with service(output, manifest, frozen, source, "pixai", device_policy=policy) as (
            _settings,
            client,
            assets,
            _import,
            profile,
            health,
            _trace,
        ):
            started = time.perf_counter()
            submitted = submit(client, output, profile, assets)
            terminal = wait_for(
                lambda: job(client, submitted["job_id"]),
                lambda result: result["state"] in TERMINAL,
                timeout=720,
                health=health,
            )
            report.update(prediction=terminal, prediction_seconds=time.perf_counter() - started)
            refs = read_refs(output, submitted["run_id"])
            report["references"] = refs
            expected = "cpu" if policy == "CPU_ONLY" else "cuda:0"
            if terminal["state"] != "SUCCEEDED" or len(refs) != 24 or {r[3] for r in refs} != {expected}:
                raise RuntimeError("prediction did not complete on the explicit device for all 24 images")
            publication = publish(client, profile, assets)
            completed = wait_for(
                lambda: job(client, publication["job_id"]),
                lambda result: result["state"] in TERMINAL,
                health=health,
            )
            if completed["state"] != "SUCCEEDED":
                raise RuntimeError("publication did not complete")
            report["publication"] = verify_publication(
                output, completed["job_id"], refs, client.call("projection_readiness")
            )
            report["prediction_and_publication_seconds"] = time.perf_counter() - started
            report["profile"] = profile
        report["resources"] = resources(output, "pixai", gpu_limit_mib=N1_GPU_LIMIT_MIB)
        phases = [line.split() for line in (output / "worker-phases.txt").read_text().splitlines()]
        starts = [float(ts) for ts, phase in phases if phase == "inference_start"]
        ends = [float(ts) for ts, phase in phases if phase == "inference_end"]
        report["inference_seconds"] = [end - start for start, end in zip(starts, ends, strict=True)]
        if (
            len(starts) != 24
            or not report["resources"]["pass"]
            or max(report["inference_seconds"]) > 30
            or report["prediction_and_publication_seconds"] > 720
            or file_hash(criteria) != report["criteria_sha256"]
            or any(file_hash(source / name) != row["sha256"] for name, row in frozen.items())
        ):
            raise RuntimeError(
                "N1 inference count, resource budget, criteria or sample identity did not hold"
            )
        report["status"] = "COLLECTED"
    except Exception as exc:
        report.update(status="ERROR", error=str(exc))
        raise
    finally:
        atomic_report(output / "quality-run.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("manifest", "fixture", "output", "criteria"):
        parser.add_argument(f"--{argument}", type=Path, required=True)
    parser.add_argument("--policy", choices=("CPU_ONLY", "GPU_ONLY"), required=True)
    args = parser.parse_args()
    collect(
        args.manifest.resolve(),
        args.fixture.resolve(),
        args.output.resolve(),
        args.policy,
        args.criteria.resolve(),
    )
