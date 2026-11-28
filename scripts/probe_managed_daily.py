"""Real PNG pilot, one isolated catalog, serial GPU queue and retained references."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import psutil

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import load_settings
from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import TERMINAL, job, json_lines, observe_job, results, service, wait_for
from scripts.daily_gpu_admission import live_check
from scripts.probe_b3d_dual_source import (
    dual_profiles,
    managed_predict,
    managed_stage_metrics,
    managed_start_gate,
    publish_dual,
    verify_receipts,
    window_samples,
)
from scripts.probe_pixai_g3 import read_refs
from scripts.probe_pixai_g3_interrupt import stale_session_rejected
from scripts.run_agent_host_acceptance import start_owned, stop_owned
from scripts.tagger_probe_support import atomic_report
from services.agent.client import AgentClient
from services.desktop.maintenance import backup, restore
from services.desktop.runtime_controller import RuntimeController, has_link


def inventory(source):
    found = {}
    for parent, dirs, files in os.walk(source):
        parent = Path(parent)
        if any(has_link(parent / name) for name in dirs + files) or has_link(parent):
            raise ValueError("pilot must not include linked files or directories")
        for name in files:
            path = parent / name
            if path.suffix.lower() == ".png":
                found[path.relative_to(source).as_posix()] = {
                    "sha256": file_hash(path),
                    "bytes": path.stat().st_size,
                }
    return dict(sorted(found.items()))


def exact(client, directory, submitted, assets, health, report, before=()):
    row = observe_job(client, submitted["job_id"], health, read_errors=report["read_errors"], timeout=240)
    refs = read_refs(directory, submitted["run_id"])
    saved = {
        item["asset_id"] for item in results(client, submitted["job_id"]) if item["state"] == "SUCCEEDED"
    }
    current = row["result"]["device_execution"]["current"]
    record = {"job": row, "refs": refs, "placement": current["placement"]}
    report["jobs"].append(record)
    if (
        row["result"]["state"] != "SUCCEEDED"
        or len(refs) != len(assets)
        or saved != set(assets)
        or {r[0] for r in refs} != set(assets)
        or not set(before) <= set(refs)
        or any(r[3] != "cuda:0" for r in refs)
    ):
        raise RuntimeError("unexpected terminal state or prediction identity")
    return record


def durable_call(client, output, op, jid):
    key = uuid4().hex
    path = {"job_id": jid}
    with (output / "recovery-intents.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps({"operation": op, "key": key, "path": path}), file=stream)
    return client.call(op, path=path, body={}, operation_key=key)


def wait_partial(client, output, submitted, size, health):
    def read():
        refs = read_refs(output, submitted["run_id"])
        state = job(client, submitted["job_id"])["state"]
        if len(refs) >= size or state in TERMINAL:
            raise RuntimeError("did not catch an active partial result")
        return refs if state == "RUNNING" else []

    return wait_for(read, bool, timeout=180, health=health)


def long_publish_client(settings):
    client = AgentClient(settings)
    opener = client.opener

    class Opener:
        def open(self, request, timeout):
            if request.full_url.split("?", 1)[0].endswith(("/preview", "/activate")):
                timeout = 120
            return opener.open(request, timeout=timeout)

    client.opener = Opener()
    return client


def imported_copy(previous, output, source, frozen, *, expected_jobs=(), checkpoint_backup=None):
    """Restore only an independently identified, stopped pilot checkpoint."""
    settings = load_settings(previous / "backend.toml")
    if settings.data_dir != previous / "data":
        raise ValueError("previous configuration must belong to the isolated pilot")
    package_path = checkpoint_backup or output / "import-backup"
    if checkpoint_backup is None:
        manifest_checksum = backup(settings, package_path)["manifest_checksum"]
    else:
        manifest_checksum = checksum(json.loads((package_path / "manifest.json").read_text(encoding="utf-8")))
    copied = output / "data"
    restore(settings, package_path, copied, manifest_checksum)
    db = copied / "db/pvi.sqlite3"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
        roots = connection.execute("SELECT root,enabled FROM libraries").fetchall()
        if len(roots) != 1 or Path(roots[0][0]).resolve() != source or roots[0][1] != 1:
            raise RuntimeError("restored catalog is outside the selected pilot root")
        jobs = set(connection.execute("SELECT job_id,state FROM jobs WHERE kind='workflows.tags.predict'"))
        if jobs != {(jid, "SUCCEEDED") for jid in expected_jobs}:
            raise RuntimeError("restored jobs do not match the requested completed checkpoint")
        files = connection.execute(
            """SELECT f.normalized_path, a.sha256, f.size, f.status
            FROM asset_files f JOIN assets a USING(asset_id)"""
        ).fetchall()
        normalized = {os.path.normcase(path): entry for path, entry in frozen.items()}
        restored = {
            os.path.normcase(str(Path(path).relative_to(source))): {"sha256": sha, "bytes": size}
            for path, sha, size, state in files
            if state == "AVAILABLE"
        }
        if len(files) != len(normalized) or restored != normalized:
            raise RuntimeError("restored file paths or hashes do not match the pilot")
        by_hash = dict(connection.execute("SELECT sha256,asset_id FROM assets"))
    if set(by_hash) != {row["sha256"] for row in frozen.values()}:
        raise RuntimeError("restored assets do not match the original bytes")
    return copied, [by_hash[row["sha256"]] for row in frozen.values()], None, None


def pair_from_catalog(client, wd, pixai):
    registered = {p["tagger_id"]: p["fingerprint"] for p in client.call("predictors")["items"]}
    profiles = {r["fingerprint"]: r for r in client.call("profiles")["items"]}
    pair = [
        profiles[registered[json.loads(path.read_text(encoding="utf-8"))["tagger_id"]]]
        for path in (wd, pixai)
    ]
    return pair, [{"source_id": p["model_source_id"], "profile_id": p["profile_id"]} for p in pair]


def warm_admission(client, profiles, asset, report, health):
    report["admission"] = []
    for profile in profiles:
        for attempt in range(3):
            health()
            try:
                client.call(
                    "preview_prediction", body={"profile_id": profile["profile_id"], "asset_ids": [asset]}
                )
            except PVIError as error:
                report["admission"].append({"profile_id": profile["profile_id"], "error": error.code})
                if attempt == 2 or error.code not in {
                    "MODEL_CHECK_BUSY",
                    "MODEL_PROCESS_UNAVAILABLE",
                    "AGENT_READ_FAILED",
                }:
                    raise
                time.sleep(0.5)
            else:
                report["admission"].append({"profile_id": profile["profile_id"], "state": "READY"})
                break


def verify_soak(jobs, states, lifetimes, assets):
    if len(jobs) != 6 or states != ["RUNNING", *["QUEUED"] * 5] or len(lifetimes) != 6:
        raise RuntimeError("missing complete six-task queue evidence")
    identities = {row["worker_pid"] for row in lifetimes}
    if (
        len(identities) != 1
        or any(not row["child"] for row in lifetimes)
        or len({tuple(row["child"]) for row in lifetimes}) != 6
        or any(a["end"] > b["start"] for a, b in zip(lifetimes, lifetimes[1:]))
    ):
        raise RuntimeError("model lifetimes do not demonstrate serial execution")
    for i, (entry, lifetime) in enumerate(zip(jobs, lifetimes, strict=True)):
        start = i // 2 * 128
        group = assets[start : start + 128]
        row = entry["job"]
        if (
            row["id"] != lifetime["job_id"]
            or row["result"]["state"] != "SUCCEEDED"
            or entry["placement"] != ("MIXED" if i % 2 == 0 else "GPU_ONLY")
            or len(entry["refs"]) != 128
            or {r[0] for r in entry["refs"]} != set(group)
            or any(r[3] != "cuda:0" for r in entry["refs"])
        ):
            raise RuntimeError("frozen queue references or identity changed")


def admission_window(client, profiles, asset, report, health, *, timeout=240, gpu_uuid=None):
    if gpu_uuid:
        report["pre_submit_gpu_mib"] = live_check(report, "before_model_admission", gpu_uuid, health)
        warm_admission(client, profiles, asset, report, health)
        report["post_admission_gpu_mib"] = live_check(report, "before_first_submit", gpu_uuid, health)
        return
    deadline = time.monotonic() + timeout
    attempts = report["admission_windows"] = []
    while True:
        gate = {"start_limit_mib": report["start_limit_mib"]}
        attempts.append(gate)
        managed_start_gate(
            gate, "pre_submit_gpu_mib", max(0, deadline - time.monotonic()), health, exclusive=True
        )
        warm_admission(client, profiles, asset, gate, health)
        health()
        gate["post_admission_gpu_mib"] = gpu_mib()
        report.update(
            pre_submit_gpu_mib=gate["pre_submit_gpu_mib"],
            post_admission_gpu_mib=gate["post_admission_gpu_mib"],
        )
        remaining = deadline - time.monotonic()
        if gate["post_admission_gpu_mib"] < report["start_limit_mib"] and remaining >= 0:
            return
        if remaining <= 0:
            raise RuntimeError("GPU background did not stay below the start budget through admission")
        time.sleep(min(2, remaining))


def run(
    source,
    output,
    wd,
    pixai,
    wd_runtime,
    prior=None,
    *,
    from_queue=False,
    checkpoint_backup=None,
    rss_timing=False,
    gpu_uuid=None,
    queue_only=False,
):
    if not source.is_dir() or source.is_relative_to(output) or output.is_relative_to(source):
        raise ValueError("pilot and acceptance output must be separate directories")
    output.mkdir(parents=True, exist_ok=False)
    frozen = inventory(source)
    report = {
        "status": "RUNNING",
        "read_errors": [],
        "jobs": [],
        "start_limit_mib": 2048,
        "mode": "daily-live" if gpu_uuid else "formal",
        "files": len(frozen),
        "unique_files": len({r["sha256"] for r in frozen.values()}),
    }
    atomic_report(output / "input-inventory.json", frozen)
    control = {}
    config = {
        "enabled": True,
        **dict(zip(("wd_ort_root", "wd_cuda_bin", "wd_cudnn_bin"), map(str, wd_runtime), strict=True)),
    }
    try:
        if report["unique_files"] < 448:
            raise RuntimeError("pilot lacks 448 distinct PNGs for frozen acceptance")
        if gpu_uuid:
            live_check(report, "outer", gpu_uuid)
        elif queue_only:
            managed_start_gate(report, "outer_gpu_mib", 240, exclusive=True)
        old = json.loads((prior / "daily-report.json").read_text(encoding="utf-8")) if from_queue else None
        if old and (not old["source_unchanged"] or len(old["jobs"]) != 6):
            raise RuntimeError("completed queue checkpoint is incomplete")
        expected_jobs = [row["job"]["id"] for row in old["jobs"]] if old else ()
        resume = (
            imported_copy(
                prior,
                output,
                source,
                frozen,
                expected_jobs=expected_jobs,
                checkpoint_backup=checkpoint_backup,
            )
            if prior
            else None
        )
        with service(
            output,
            wd,
            frozen,
            source,
            "pixai",
            additional_manifest=pixai,
            device_policy="AUTO",
            wd_allow_mixed_cuda=True,
            model_processes=config,
            control=control,
            managed_trace=True,
            sampler_high_priority=True,
            rss_timing=rss_timing,
            gpu_uuid=gpu_uuid,
            recursive_import=True,
            resume=resume,
        ) as active:
            settings, client, asset_list, _, wd_profile, health, _ = active
            assets = list(dict.fromkeys(asset_list))
            report["imported_assets"] = len(assets)
            profiles, members = (
                pair_from_catalog(client, wd, pixai)
                if resume
                else dual_profiles(client, wd_profile, json.loads(pixai.read_text(encoding="utf-8")))
            )
            report["old_epoch"] = client.call("runtime")["epoch"]
            prior_url = control["controller"].probe(settings)["url"]
            old_worker = psutil.Process(int((output / "worker-observer.pid").read_text()))
            if old:
                lifetimes = json_lines(prior / "managed-lifetimes.jsonl")
                verify_soak(old["jobs"], old["queue_states"], lifetimes, assets)
                for entry in old["jobs"]:
                    row = entry["job"]["result"]
                    refs = read_refs(output, row["device_execution"]["current"]["run_id"])
                    if [list(r) for r in refs] != entry["refs"] or row["boot_epoch"] != old["old_epoch"]:
                        raise RuntimeError("restored queue does not preserve the exact predictions and epoch")
                report.update(
                    jobs=old["jobs"],
                    lifetimes=lifetimes,
                    queue_states=old["queue_states"],
                    soak_epoch=old["old_epoch"],
                    soak_seconds=old["soak_seconds"],
                    soak_checkpoint=prior.name,
                )
            else:
                admission_window(client, profiles, assets[0], report, health, gpu_uuid=gpu_uuid)
                groups = [assets[n : n + 128] for n in range(0, 384, 128)]
                started = time.monotonic()
                pending = [
                    (managed_predict(client, output, profile, group, f"{i}-{name}"), group)
                    for i, group in enumerate(groups)
                    for profile, name in zip(profiles, ("wd", "pixai"), strict=True)
                ]
                report["queue_states"] = [job(client, w["job_id"])["state"] for w, _ in pending]
                if report["queue_states"] != ["RUNNING", *["QUEUED"] * 5]:
                    raise RuntimeError("six-job FIFO was not observed")
                for submitted, group in pending:
                    exact(client, output, submitted, group, health, report)
                report["soak_seconds"] = time.monotonic() - started
                trace_path = output / "managed-lifetimes.jsonl"
                lifetimes = wait_for(
                    lambda: json_lines(trace_path) if trace_path.exists() else [],
                    lambda rows: len(rows) >= 6,
                    timeout=8,
                    health=health,
                )
                verify_soak(report["jobs"], report["queue_states"], lifetimes, assets)
                if client.call("runtime")["epoch"] != report["old_epoch"]:
                    raise RuntimeError("soak epoch changed")
                report.update(lifetimes=lifetimes, soak_epoch=report["old_epoch"])
            if queue_only:
                wait_for(
                    time.monotonic, lambda now: now >= lifetimes[-1]["end"] + 1, timeout=4, health=health
                )
                report["status"] = "QUEUE_COMPLETE"
                return
            recovery = assets[384:448]
            admission_window(client, profiles, recovery[0], report, health, gpu_uuid=gpu_uuid)
            wd_job, px_job = [
                managed_predict(client, output, p, recovery, f"recovery-{name}")
                for p, name in zip(profiles, ("wd", "pixai"), strict=True)
            ]
            wd_before = wait_partial(client, output, wd_job, len(recovery), health)
            durable_call(client, output, "cancel_job", wd_job["job_id"])
            wd_cancel = wait_for(
                lambda: job(client, wd_job["job_id"]),
                lambda r: r["state"] in TERMINAL,
                timeout=60,
                health=health,
            )
            wd_checkpoint = read_refs(output, wd_job["run_id"])
            report["cancel"] = {"state": wd_cancel["state"], "checkpoint": wd_checkpoint}
            if (
                wd_cancel["state"] != "CANCELLED"
                or not 0 < len(wd_checkpoint) < len(recovery)
                or not set(wd_before) <= set(wd_checkpoint)
            ):
                raise RuntimeError("cancel checkpoint did not retain committed predictions")
            wd_retry = durable_call(client, output, "retry_job", wd_job["job_id"])
            report["cancel"].update(original_job_id=wd_job["job_id"], retry_job_id=wd_retry["job_id"])
            px_before = wait_partial(client, output, px_job, len(recovery), health)
            if old_worker.pid not in {p.pid for p in control["root"].children(recursive=True)}:
                raise RuntimeError("refusing to interrupt a worker outside the pilot service")
            models = [
                p
                for p in old_worker.children()
                if any("services.worker.model_entry" in a for a in p.cmdline())
            ]
            if len(models) != 1 or job(client, px_job["job_id"])["state"] != "RUNNING":
                raise RuntimeError("no unique owned model child")
            old_worker.kill()
            old_worker.wait(timeout=10)
            models[0].wait(timeout=10)
            px_checkpoint = read_refs(output, px_job["run_id"])
            if not set(px_before) <= set(px_checkpoint) or len(px_checkpoint) >= len(recovery):
                raise RuntimeError("restart did not retain partial references")
            report["restart"] = {
                "checkpoint": px_checkpoint,
                "job_id": px_job["job_id"],
                "run_id": px_job["run_id"],
                "old_worker": old_worker.pid,
                "old_model": models[0].pid,
            }
        controller = RuntimeController()
        sampler = None
        restart = output / "restart-sampling"
        restart.mkdir()
        try:
            if gpu_uuid:
                report["restart_gpu_mib"] = live_check(report, "before_restart", gpu_uuid)
            else:
                managed_start_gate(report, "restart_gpu_mib", 240, exclusive=True)
            start_owned(controller, settings, output / "backend.toml")
            sampler = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "scripts.b3d_service_sampler",
                    str(restart),
                    str(controller.child.pid),
                    "pixai",
                    "--high-priority",
                    *(["--rss-timing"] if rss_timing else []),
                    *([f"--gpu-uuid={gpu_uuid}"] if gpu_uuid else []),
                ],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

            def recovered_health():
                if (restart / "sampler.fault").exists() or sampler.poll() is not None:
                    raise RuntimeError("restart resource sampler faulted")

            client = AgentClient(settings)
            report["publication_client_timeout_seconds"] = 30
            runtime = wait_for(
                lambda: client.call("runtime"),
                lambda r: r["worker_online"],
                timeout=45,
                health=recovered_health,
            )
            report["new_epoch"] = runtime["epoch"]
            intents = json_lines(output / "prediction-intents.jsonl")
            intent = next(row for row in intents if row["key"] == "b3d-managed-predict-recovery-pixai")
            replay = client.call("predict", body=intent["body"], operation_key=intent["key"])
            if (
                replay["job_id"] != px_job["job_id"]
                or replay["run_id"] != px_job["run_id"]
                or report["old_epoch"] == report["new_epoch"]
                or not stale_session_rejected(prior_url, intent)
            ):
                raise RuntimeError("restart receipt/session evidence did not match")
            px_final = exact(client, output, px_job, recovery, recovered_health, report, px_checkpoint)
            wd_final = exact(
                client,
                output,
                wd_job | {"job_id": wd_retry["job_id"]},
                recovery,
                recovered_health,
                report,
                wd_checkpoint,
            )
            if px_final["job"]["result"]["attempts"] < 2:
                raise RuntimeError("interrupted job did not resume the original claim")
            if (
                wd_final["job"]["result"]["retry_of"] != wd_job["job_id"]
                or wd_final["placement"] != "MIXED"
                or px_final["placement"] != "GPU_ONLY"
            ):
                raise RuntimeError("explicit retry lineage or recovered GPU placement changed")
            report.update(
                publish_dual(
                    client,
                    output,
                    assets[:448],
                    profiles,
                    members,
                    recovered_health,
                    896,
                    report,
                    [],
                    timeout=300,
                )
            )
            report["receipts"] = verify_receipts(
                output, report["readiness"]["active_source_set_id"], report["publication_job"]["id"]
            )
            report["status"] = "PASS"
        finally:
            try:
                if sampler:
                    (restart / "sampler.stop").touch()
                    try:
                        report["restart_sampler_exit"] = sampler.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        sampler.kill()
                        report["restart_sampler_exit"] = sampler.wait(timeout=4)
            finally:
                report["restart_cleanup"] = stop_owned(controller, settings)
                if report["restart_cleanup"]["state"] != "STOPPED" or report.get("restart_sampler_exit", 0):
                    report["status"] = "ERROR"
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc), code=getattr(exc, "code", None))
        raise
    finally:
        try:
            report["source_unchanged"] = inventory(source) == frozen
        except (OSError, ValueError) as exc:
            report["source_unchanged"] = False
            report["source_verification_error"] = type(exc).__name__
        if not report["source_unchanged"]:
            if report["status"] == "QUEUE_COMPLETE":
                report["status"] = "ERROR"
                atomic_report(output / "daily-report.json", report)
                raise RuntimeError("Pilot source changed")
            report["status"] = "ERROR"
        if report["status"] == "QUEUE_COMPLETE":
            try:
                report.update(queue_resources(output, report, gpu_uuid))
            except Exception as exc:
                report.update(status="ERROR", error=str(exc))
                raise
            finally:
                atomic_report(output / "daily-report.json", report)
        else:
            atomic_report(output / "daily-report.json", report)
    if report["status"] != "PASS":
        raise RuntimeError("pilot evidence incomplete")


def queue_resources(output, report, gpu_uuid):
    rss, gpu, timing = (json_lines(output / f"{kind}.jsonl") for kind in ("rss", "gpu", "rss-timing"))
    if [r["time"] for r in rss] != [r["time"] for r in timing]:
        raise RuntimeError("RSS timing records do not match raw samples")
    if gpu_uuid and {r.get("uuid") for r in gpu} != {gpu_uuid}:
        raise RuntimeError("NVML samples do not match the chosen GPU")
    events = report["lifetimes"]
    stages = [
        managed_stage_metrics(rss, gpu, stage, ("wd", "pixai")[index % 2])
        for index, stage in enumerate(events)
    ]
    start, end = events[0]["start"], events[-1]["end"]
    _, covered, rss_gap = window_samples(rss, start, end)
    gpu_rows, gpu_covered, gpu_gap = window_samples(gpu, start, end)
    peak = max(row["mib"] for row in gpu_rows)
    resources = (
        covered
        and gpu_covered
        and rss_gap <= 0.25
        and gpu_gap <= 2
        and peak <= 6144
        and all(stage["pass"] for stage in stages)
    )
    return dict(
        status="PASS",
        stages=stages,
        resources_pass=resources,
        rss_gap=rss_gap,
        gpu_gap=gpu_gap,
        gpu_peak_mib=peak,
        paired_samples=len(rss),
        refs_count=sum(len(entry["refs"]) for entry in report["jobs"]),
        formal_pass=resources
        and (not gpu_uuid or all(row["used_mib"] < 2048 for row in report["live_preflight"].values())),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("source", "output", "wd", "pixai"):
        parser.add_argument(f"--{field}", type=Path, required=True)
    parser.add_argument("--wd-runtime", nargs=3, type=Path, required=True)
    parser.add_argument("--rss-timing", action="store_true", help="Record RSS sampling phase durations")
    parser.add_argument("--daily-live", action="store_true", help="Opt in to RTX 5080 live headroom checks")
    parser.add_argument("--gpu-uuid", help="Exact RTX 5080 UUID for the live profile")
    parser.add_argument("--queue-only", action="store_true", help="Run and audit just the six-job queue")
    resume_mode = parser.add_mutually_exclusive_group()
    resume_mode.add_argument("--from-import", type=Path)
    resume_mode.add_argument("--from-completed-queue", type=Path)
    parser.add_argument(
        "--checkpoint-backup", type=Path, help="Use a pre-existing checked backup of the completed queue"
    )
    args = parser.parse_args()
    if args.daily_live != bool(args.gpu_uuid):
        parser.error("--daily-live and --gpu-uuid must be used together")
    if args.queue_only and (not args.rss_timing or args.from_completed_queue):
        parser.error("--queue-only requires --rss-timing and a fresh or import-only pilot")
    if args.checkpoint_backup and not args.from_completed_queue:
        parser.error("--checkpoint-backup requires --from-completed-queue")
    prior = args.from_import or args.from_completed_queue
    run(
        args.source.resolve(strict=True),
        args.output.resolve(),
        args.wd.resolve(strict=True),
        args.pixai.resolve(strict=True),
        tuple(p.resolve(strict=True) for p in args.wd_runtime),
        prior.resolve(strict=True) if prior else None,
        from_queue=args.from_completed_queue is not None,
        checkpoint_backup=args.checkpoint_backup.resolve(strict=True) if args.checkpoint_backup else None,
        rss_timing=args.rss_timing,
        gpu_uuid=args.gpu_uuid,
        queue_only=args.queue_only,
    )
