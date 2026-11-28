"""Verify the two N3 capacity boundaries with real PixAI and a controlled GPU fault."""

import argparse
import json
import shutil
import time
from collections import Counter
from pathlib import Path

from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import (
    TERMINAL,
    job,
    json_lines,
    phases,
    resources,
    results,
    sample_coverage,
    service,
    wait_for,
)
from scripts.probe_pixai_g3 import read_refs, submit
from scripts.tagger_probe_support import atomic_report


def run(manifest, fixture, g0, output, completed, sampler_above_normal=False, sampler_high_priority=False):
    output.mkdir(parents=True, exist_ok=False)
    report = {
        "status": "RUNNING",
        "gpu_successes_before_fault": completed,
        "fault": "injected",
        "sampler_above_normal": sampler_above_normal,
        "sampler_high_priority": sampler_high_priority,
    }
    try:
        report["background_gpu_mib"] = gpu_mib()
        if report["background_gpu_mib"] > 2048:
            raise RuntimeError("GPU background exceeds start budget")
        expected = json.loads((g0 / "dual-report.json").read_text(encoding="utf-8"))["samples"]
        full = json.loads((fixture / "samples.json").read_text(encoding="utf-8"))
        extra = "0-03.png"
        if (
            len(expected) != 24
            or extra in expected
            or any(full[name] != spec for name, spec in expected.items())
        ):
            raise RuntimeError("frozen N3 selection differs from G0 plus one")
        expected[extra] = full[extra]
        source = output / "samples"
        source.mkdir()
        for name, spec in expected.items():
            shutil.copyfile(fixture / "samples" / name, source / name)
            if file_hash(source / name) != spec["sha256"]:
                raise RuntimeError("sample hash differs")
        report.update(samples=expected, manifest_sha256=file_hash(manifest))
        with service(
            output,
            manifest,
            expected,
            source,
            "pixai",
            device_policy="AUTO",
            inject_after_gpu=completed,
            sampler_above_normal=sampler_above_normal,
            sampler_high_priority=sampler_high_priority,
        ) as (_, client, assets, _, profile, health, trace):
            started = time.monotonic()
            run_info = submit(client, output, profile, assets)
            jid = run_info["job_id"]

            def poll():
                row = job(client, jid)
                current = row.get("device_execution", {}).get("current") or {}
                if (
                    completed
                    and row["state"] not in TERMINAL
                    and current.get("fallback_reason")
                    and "gpu_checkpoint" not in report
                ):
                    report["gpu_checkpoint"] = [
                        ref for ref in read_refs(output, run_info["run_id"]) if ref[3] == "cuda:0"
                    ]
                return row

            done = wait_for(poll, lambda row: row["state"] in TERMINAL, 720, health)
            terminal = time.monotonic()
            report.update(job=done, elapsed=terminal - started, items=results(client, jid))
            refs = read_refs(output, run_info["run_id"])
            report["refs"] = refs
            events = phases(trace)
            times = [
                [stamp for stamp, event in events if event == f"cpu_{phase}"] for phase in ("start", "end")
            ]
            report["cpu_durations"] = [end - start for start, end in zip(*times, strict=True)]
            if sum(event == "injected_gpu_exhaustion" for _, event in events) != 1:
                raise RuntimeError("did not inject exactly one GPU fault")
            if completed:
                execution = done["device_execution"]
                current = execution["current"]
                if (
                    done["state"] != "SUCCEEDED"
                    or len(report["items"]) != 25
                    or {item["asset_id"] for item in report["items"] if item["state"] == "SUCCEEDED"}
                    != set(assets)
                    or execution["policy"] != "AUTO"
                    or execution["initial_device"] != "gpu"
                    or current["device"] != "cpu"
                    or current["active_recipe_id"] != execution["recipes"]["cpu"]
                    or current["fallback_reason"] != "PREDICTOR_RESOURCE_EXHAUSTED"
                    or report.get("gpu_checkpoint") != [ref for ref in refs if ref[3] == "cuda:0"]
                    or {row[0] for row in refs} != set(assets)
                    or Counter(row[3] for row in refs) != {"cuda:0": 1, "cpu": 24}
                    or len(report["cpu_durations"]) != 24
                    or max(report["cpu_durations"]) > 30
                    or report["elapsed"] > 720
                ):
                    raise RuntimeError("24-remaining fallback missed an identity or time gate")
            elif (
                done["state"] != "FAILED"
                or done["error"]["code"] != "MODEL_CPU_FALLBACK_LIMIT"
                or done["error"]["gpu_reason"] != "PREDICTOR_RESOURCE_EXHAUSTED"
                or done["device_execution"]["current"]["device"] != "cuda:0"
                or refs
                or report["cpu_durations"]
            ):
                raise RuntimeError("25-remaining fallback did not stop before CPU work")
            worker_pid = int((output / "worker-observer.pid").read_text(encoding="utf-8"))
            window_end = max(terminal, events[-1][0])
            wait_for(
                lambda: min(json_lines(output / name)[-1]["time"] for name in ("gpu.jsonl", "rss.jsonl")),
                lambda stamp: stamp >= window_end,
                timeout=3,
                health=health,
            )
            report["measurement_window"] = {"start": started, "end": window_end, "worker_pid": worker_pid}
        report["resources"] = resources(output, "pixai", gpu_limit_mib=12288)
        report["resources"]["coverage_pass"] = sample_coverage(output, worker_pid, started, window_end)
        report["resources"]["pass"] &= report["resources"]["coverage_pass"]
        if not report["resources"]["pass"]:
            raise RuntimeError("N3 resource gate failed")
        report["status"] = "PASS"
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc))
        raise
    finally:
        atomic_report(output / "n3.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "fixture", "g0", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--completed", type=int, choices=(0, 1), required=True)
    priority = parser.add_mutually_exclusive_group()
    priority.add_argument("--sampler-above-normal", action="store_true")
    priority.add_argument("--sampler-high-priority", action="store_true")
    args = parser.parse_args()
    run(
        args.manifest.resolve(),
        args.fixture.resolve(),
        args.g0.resolve(),
        args.output.resolve(),
        args.completed,
        args.sampler_above_normal,
        args.sampler_high_priority,
    )
