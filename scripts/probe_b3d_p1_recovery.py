"""Observe fixed PixAI CUDA work while stopping or interrupting the owned service."""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import TERMINAL, job, publish, resources, results, service, wait_for
from scripts.probe_b3d_p1_aux import assignments, prepare
from scripts.probe_pixai_g3 import submit, verify_publication
from scripts.probe_pixai_g3_interrupt import events, observe_window, owned_worker, stale_session_rejected
from scripts.run_agent_host_acceptance import start_owned, stop_owned
from scripts.tagger_probe_support import atomic_report
from services.agent.client import AgentClient
from services.desktop.runtime_controller import RuntimeController


def normal_stop(output, control, settings, worker, marker):
    wait_for(
        control["controller"].child.poll,
        lambda code: code is not None,
        timeout=45,
        health=lambda: check_fault(output),
    )
    result = stop_owned(control["controller"], settings)
    timeline = [event for event in events(output / "native.jsonl") if event["pid"] == worker.pid]
    starts = {event["op_id"]: event for event in timeline if event["event"] == "gpu_pending"}
    ends = {event["op_id"]: event for event in timeline if event["event"] == "gpu_complete"}
    start, end = starts.get(marker["op_id"]), ends.get(marker["op_id"])
    overlap = (
        marker["pid"] == worker.pid
        and start
        and end
        and marker["pending_after"]
        and start["ts"] <= marker["requested"] <= end["ts"]
    )
    if result["state"] != "STOPPED" or worker.is_running():
        raise RuntimeError("normal supervisor stop did not complete")
    return {
        "stopped": result,
        "request": marker,
        "native_overlap": {"pending": start, "complete": end} if overlap else None,
    }


def check_fault(output):
    if (output / "sampler.fault").exists():
        raise RuntimeError("P1 recovery resource sampler faulted")


def resume(output, settings, profile, assets, submitted, before, prior_url, old_epoch, report):
    directory = output / "resume-sampling"
    directory.mkdir()
    controller = RuntimeController()
    sampler = None
    try:
        start_owned(controller, settings, output / "backend.toml")
        sampler = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "scripts.b3d_service_sampler",
                str(directory),
                str(controller.child.pid),
                "pixai",
                "--above-normal",
            ],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        def health():
            if sampler.poll() is not None or (directory / "sampler.fault").exists():
                raise RuntimeError("resume sampler failed")

        client = AgentClient(settings)
        runtime = wait_for(
            lambda: client.call("runtime"), lambda row: row["worker_online"], timeout=30, health=health
        )
        intent = json.loads((output / "intent.json").read_text(encoding="utf-8"))
        jid = submitted["job_id"]
        report.update(
            new_epoch=runtime["epoch"], old_session_rejected=stale_session_rejected(prior_url, intent)
        )
        if runtime["epoch"] == old_epoch or not report["old_session_rejected"]:
            raise RuntimeError("old service epoch or session is still active")
        replay = client.call("predict", body=intent["body"], operation_key=intent["key"])
        if replay["job_id"] != jid or replay["run_id"] != submitted["run_id"]:
            raise RuntimeError("original submission receipt changed")
        initial = job(client, jid)
        report["original_after_restart"] = initial
        if initial["state"] == "CANCELLED" and report["mode"] == "stop":
            key = uuid4().hex
            atomic_report(output / "retry-intent.json", {"job_id": jid, "key": key})
            jid = client.call("retry_job", path={"job_id": jid}, body={}, operation_key=key)["job_id"]
        done = wait_for(
            lambda: job(client, jid), lambda row: row["state"] in TERMINAL, timeout=150, health=health
        )
        refs = assignments(output, profile)
        successes = {row["asset_id"] for row in results(client, jid) if row["state"] == "SUCCEEDED"}
        if (
            done["state"] != "SUCCEEDED"
            or successes != set(assets)
            or {row[0] for row in refs} != set(assets)
            or not set(before) <= set(refs)
            or (report["mode"] == "kill" and done["attempts"] < 2)
        ):
            raise RuntimeError("same frozen job or retained predictions did not recover")
        report.update(recovered_job=done, references=refs)
        published = publish(client, profile, assets)
        terminal = wait_for(
            lambda: job(client, published["job_id"]),
            lambda row: row["state"] in TERMINAL,
            timeout=150,
            health=health,
        )
        if terminal["state"] != "SUCCEEDED":
            raise RuntimeError("recovered publication failed")
        report["publication"] = verify_publication(
            output, terminal["job_id"], refs, client.call("projection_readiness")
        )
    finally:
        try:
            if sampler is not None:
                (directory / "sampler.stop").touch()
                report["restart_sampler_exit"] = sampler.wait(timeout=8)
        finally:
            report["restart_cleanup"] = stop_owned(controller, settings)
    report["restart_resources"] = resources(directory, "pixai")


def run(manifest, fixture, output, mode):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "mode": mode, "policy": "FIXED"}
    try:
        source, frozen = prepare(fixture, output, False)
        report.update(samples=frozen, manifest_sha256=file_hash(manifest), background_gpu_mib=gpu_mib())
        if report["background_gpu_mib"] > 2048:
            raise RuntimeError("GPU background exceeds P1 start budget")
        control = {}
        with service(
            output,
            manifest,
            frozen,
            source,
            "pixai",
            g3_mode="N1-STOP" if mode == "stop" else "N1",
            control=control,
            sampler_above_normal=True,
        ) as active:
            settings, client, assets, _, profile, health, _ = active
            report["old_epoch"] = client.call("runtime")["epoch"]
            prior_url = control["controller"].probe(settings)["url"]
            if mode == "stop":
                (output / "sampler.parent-exit-allowed").touch()
                control["intentional_stop"] = True
            marker = wait_for(
                lambda: next((e for e in events(output / "native.jsonl") if e["event"] == "worker"), None),
                bool,
                timeout=10,
                health=health,
            )
            worker, identity = owned_worker(control["root"], marker, settings.data_dir)
            submitted = submit(client, output, profile, assets)
            report["original"] = {key: submitted[key] for key in ("job_id", "run_id")}
            if mode == "kill":
                worker, identity, marker, _ = observe_window(
                    output, control, settings, "N1", health, armed=(worker, identity)
                )
                report.update(worker=identity, pending_marker=marker, action_ts=time.perf_counter())
                worker.kill()
                worker.wait(timeout=15)
                report["worker_exited"] = not worker.is_running()
                report["observed_completion"] = any(
                    row["event"] == "gpu_complete"
                    and row["pid"] == worker.pid
                    and row["op_id"] == marker["op_id"]
                    for row in events(output / "native.jsonl")
                )
                matched = report["worker_exited"] and not report["observed_completion"]
            else:
                report["worker"] = marker
                marker = wait_for(
                    lambda: next(
                        (e for e in events(output / "native.jsonl") if e["event"] == "gpu_stop_requested"),
                        None,
                    ),
                    bool,
                    timeout=120,
                    health=lambda: check_fault(output),
                )
                report["stop"] = normal_stop(output, control, settings, worker, marker)
                matched = report["stop"]["native_overlap"] is not None
            before = assignments(output, profile)
            report["references_before_restart"] = before
            if not before or len(before) >= len(assets):
                raise RuntimeError("interruption did not retain a partial set of assignments")
        resume(output, settings, profile, assets, submitted, before, prior_url, report["old_epoch"], report)
        report["before_resources"] = resources(output, "pixai")
        cleanup = json.loads((output / "cleanup.json").read_text(encoding="utf-8"))
        if (
            not report["before_resources"]["pass"]
            or not report["restart_resources"]["pass"]
            or cleanup["state"] != "STOPPED"
            or cleanup["sampler_exit"] != 0
            or report["restart_sampler_exit"] != 0
            or report["restart_cleanup"]["state"] != "STOPPED"
            or (output / "sampler.fault").exists()
            or (output / "resume-sampling/sampler.fault").exists()
        ):
            raise RuntimeError("P1 recovery resource gate failed")
        report["status"] = "PASS" if matched else "RECOVERED_NATIVE_WINDOW_UNPROVEN"
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc))
        raise
    finally:
        atomic_report(output / "recovery.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "fixture", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--mode", choices=("stop", "kill"), required=True)
    args = parser.parse_args()
    run(args.manifest.resolve(), args.fixture.resolve(), args.output.resolve(), args.mode)
    summary = json.loads((args.output / "recovery.json").read_text(encoding="utf-8"))
    raise SystemExit(0 if summary["status"] == "PASS" else 1)
