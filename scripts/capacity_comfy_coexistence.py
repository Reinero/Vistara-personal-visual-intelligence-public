"""Exercise production tagger admission while an independently owned ComfyUI uses the same NVIDIA device."""

import argparse
import csv
import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from time import monotonic

from PIL import Image, ImageDraw

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import GpuBudgetConfig, load_settings
from pvi_core.vision.tagging import file_hash
from scripts.benchmark_b3d_service import TERMINAL, job, predict, service, wait_for


def gpu_sample(uuid, comfy_pid):
    flags = ["nvidia-smi", "--id", uuid, "--format=csv,noheader,nounits"]
    options = dict(text=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    output = subprocess.check_output(
        [*flags, "--query-gpu=name,uuid,pci.bus_id,memory.total,memory.used,memory.free,utilization.gpu"],
        **options,
    )
    name, observed, pci, total, used, free, utilization = next(
        csv.reader(output.splitlines(), skipinitialspace=True)
    )
    if observed != uuid:
        raise RuntimeError("GPU UUID differs from the explicitly selected trial device")
    output = subprocess.check_output([*flags, "--query-compute-apps=pid,used_gpu_memory"], **options)
    processes = {int(pid): value for pid, value in csv.reader(output.splitlines(), skipinitialspace=True)}
    return {
        "name": name,
        "uuid": uuid,
        "pci_bus_id": pci,
        "total_mib": int(total),
        "used_mib": int(used),
        "free_mib": int(free),
        "utilization_pct": int(utilization),
        "monotonic": monotonic(),
        "comfy_pid": comfy_pid,
        "comfy_on_target": comfy_pid in processes,
        "comfy_memory_mib": processes.get(comfy_pid),
    }


def run(target, manifest, profile, uuid, comfy_pid, policy, model, assets):
    initial = gpu_sample(uuid, comfy_pid)
    if not initial["comfy_on_target"]:
        raise RuntimeError("ComfyUI PID was not observed on the trial device")
    target.mkdir()
    source = target / "samples"
    source.mkdir()
    expected = {}
    for index in range(assets):
        image = Image.new("RGB", (256, 256), "white")
        ImageDraw.Draw(image).ellipse((40, 24, 218, 230), fill=(16 + index, 129, 129))
        sample = source / f"admission-{index:02d}.png"
        image.save(sample)
        expected[sample.name] = {"sha256": file_hash(sample)}
    runtime = load_settings(profile).model_processes.model_copy(
        update={
            "gpu_budget": GpuBudgetConfig(uuid=uuid, load_reserve_mib=2048, inference_reserve_mib=512),
        }
    )
    stop = Event()
    samples = [initial]
    sampler_errors = []

    def sample_pressure():
        while not stop.wait(2):
            try:
                samples.append(gpu_sample(uuid, comfy_pid))
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                sampler_errors.append(type(exc).__name__)

    sampler = Thread(target=sample_pressure, daemon=True)
    sampler.start()
    report = {
        "policy": policy,
        "model": model,
        "asset_count": assets,
        "manifest_sha256": file_hash(manifest),
        "samples": samples,
        "sampling_error_types": sampler_errors,
    }
    try:
        with service(
            target,
            manifest,
            expected,
            source,
            model,
            device_policy=policy,
            wd_allow_mixed_cuda=model == "wd",
            model_processes=runtime.model_dump(),
        ) as (settings, client, assets, _, tag_profile, health, _):
            report["before_submit"] = gpu_sample(uuid, comfy_pid)
            started = monotonic()
            submitted = predict(client, tag_profile, assets)
            terminal = wait_for(
                lambda: job(client, submitted["job_id"]),
                lambda j: j["state"] in TERMINAL,
                timeout=180,
                health=health,
            )
            report.update(
                job_state=terminal["state"], job_error=terminal.get("error"), seconds=monotonic() - started
            )
            database = settings.data_dir / "db/pvi.sqlite3"
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                report["devices"] = dict(
                    db.execute(
                        "SELECT json_extract(e.recipe_json,'$.device'),count(*) FROM tag_run_prediction_refs r "
                        "JOIN tag_prediction_artifacts p USING(prediction_id) JOIN tag_execution_recipes e "
                        "USING(execution_recipe_id) WHERE r.run_id=? GROUP BY 1",
                        (submitted["run_id"],),
                    )
                )
                reason = db.execute(
                    "SELECT fallback_reason FROM tag_run_device_state WHERE run_id=?",
                    (submitted["run_id"],),
                ).fetchone()
                report["fallback_reason"] = reason[0] if reason else None
                report["item_errors"] = [
                    row[0]
                    for row in db.execute(
                        "SELECT error_code FROM job_items WHERE job_id=? AND error_code IS NOT NULL",
                        (submitted["job_id"],),
                    )
                ]
    except PVIError as exc:
        report["service_error_code"] = exc.code
        raise
    finally:
        stop.set()
        sampler.join(timeout=17)
        cleanup = target / "cleanup.json"
        if cleanup.is_file():
            report["cleanup"] = json.loads(cleanup.read_bytes())["state"]
        try:
            report["after_stop"] = gpu_sample(uuid, comfy_pid)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            sampler_errors.append(type(exc).__name__)
        (target / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--gpu-uuid", required=True)
    parser.add_argument("--comfy-pid", required=True, type=int)
    parser.add_argument("--policy", choices=("GPU_ONLY", "AUTO"), required=True)
    parser.add_argument("--model", choices=("wd", "pixai"), default="wd")
    parser.add_argument("--assets", type=int, choices=(1, 24, 25), default=1)
    args = parser.parse_args()
    run(
        args.target.resolve(),
        args.manifest.resolve(),
        args.profile.resolve(),
        args.gpu_uuid,
        args.comfy_pid,
        args.policy,
        args.model,
        args.assets,
    )
