"""Exercise WD recipe admission, real inference, and persistent fallback via the production service."""

import argparse
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from pvi_core.platform.adapters.database import Database
from pvi_core.platform.adapters.maintenance import backup, restore
from pvi_core.vision.wd_execution import CPU, CUDA
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import TERMINAL, job, phases, publish, service, wait_for, write
from scripts.probe_pixai_g3 import prepare, read_refs, submit, verify_publication
from scripts.probe_pixai_g3_interrupt import events, owned_worker, stale_session_rejected
from scripts.run_agent_host_acceptance import start_owned, stop_owned
from scripts.tagger_probe_support import atomic_report, check
from services.agent.client import AgentClient
from services.desktop.runtime_controller import RuntimeController, write_profile


def install_fault(directory, mode):
    """Inject a CUDA EP error after real success, then expose a controlled CPU wait point."""
    import onnxruntime as ort
    import psutil
    from onnxruntime.capi import _pybind_state as native

    directory = Path(directory)
    worker = psutil.Process()
    pid = os.getpid()

    def emit(event, **data):
        with (directory / "native.jsonl").open("a", encoding="utf-8") as stream:
            print(json.dumps(dict(event=event, pid=pid, ts=time.perf_counter(), **data)), file=stream)

    emit("worker", created=worker.create_time())
    upstream = ort.InferenceSession.run
    successes = {CPU: 0, CUDA: 0}
    injected = False
    cpu_failed = False

    def observed(session, *args, **kwargs):
        nonlocal injected, cpu_failed
        ep = session.get_providers()[0]
        if ep == CUDA and successes[CUDA] == 1 and not injected:
            injected = True
            emit("injected_cuda_ep_failure")
            raise native.EPFail("WD N2 isolated acceptance: CUDA provider failure")
        if ep == CPU and mode == "cpu-failure" and not cpu_failed:
            cpu_failed = True
            emit("injected_cpu_failure")
            raise native.Fail("WD N2 isolated acceptance: CPU inference failure")
        if ep == CPU and mode in {"fallback", "cancel"} and successes[CPU] == 1:
            emit("cpu_checkpoint_wait")
            deadline = time.perf_counter() + 20
            while not (directory / "continue-cpu-probe").exists() and time.perf_counter() < deadline:
                time.sleep(0.02)
        outcome = upstream(session, *args, **kwargs)
        successes[ep] += 1
        return outcome

    ort.InferenceSession.run = observed


def run(manifest, fixture, output, mode):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "mode": mode}
    fault_modes = {"fallback", "cancel", "cpu-failure"}
    count = 24 if mode == "mixed" else 3
    try:
        if mode != "unavailable":
            report["background_gpu_mib"] = gpu_mib()
            check(report["background_gpu_mib"] <= 8192, "WD GPU background exceeds 8 GiB")
        source, frozen = prepare(fixture, output, count)
        control = {}
        with service(
            output,
            manifest,
            frozen,
            source,
            "wd",
            device_policy="GPU_ONLY" if mode == "strict" else "AUTO",
            control=control,
            wd_allow_mixed_cuda=True,
            wd_fault=mode if mode in fault_modes else None,
            sample_gpu=mode != "unavailable",
        ) as (settings, client, assets, _import, profile, health, trace):
            prior_url = control["controller"].probe(settings)["url"]
            epoch = client.call("runtime")["epoch"]
            intent = submit(client, output, profile, assets)
            jid, rid = intent["job_id"], intent["run_id"]
            report.update(job_id=jid, run_id=rid, epoch=epoch)
            if mode in {"fallback", "cancel"}:
                marker = wait_for(
                    lambda: next(
                        (
                            row
                            for row in events(output / "native.jsonl")
                            if row["event"] == "cpu_checkpoint_wait"
                        ),
                        None,
                    ),
                    bool,
                    health=health,
                    timeout=60,
                )
                state = job(client, jid)["device_execution"]["current"]
                before = read_refs(output, rid)
                check(sorted(row[3] for row in before) == ["cpu", "cuda:0"])
                check(
                    state["placement"] == "CPU_ONLY" and state["fallback_reason"] == "MODEL_GPU_UNAVAILABLE"
                )
                if mode == "fallback":
                    worker, identity = owned_worker(control["root"], marker, settings.data_dir)
                    worker.kill()
                    worker.wait(timeout=15)
                    report.update(
                        committed_before_restart=before, stopped_worker=identity, fallback_state=state
                    )
                else:
                    write(client, "cancel_job", {}, path={"job_id": jid})
                    (output / "continue-cpu-probe").touch()
                    terminal = wait_for(
                        lambda: job(client, jid), lambda row: row["state"] in TERMINAL, health=health
                    )
                    check(terminal["state"] == "CANCELLED" and read_refs(output, rid) == before)
                    report.update(prediction=terminal, references=before)
            else:
                terminal = wait_for(
                    lambda: job(client, jid), lambda row: row["state"] in TERMINAL, health=health
                )
                refs = legacy_refs(output, profile) if mode == "unavailable" else read_refs(output, rid)
                report.update(prediction=terminal, references=refs)
                if mode == "strict":
                    items = client.call("job_items", path={"job_id": jid})["items"]
                    check(terminal["state"] == "FAILED" and not refs and len(items) == count)
                    check({item["error_code"] for item in items} == {"MODEL_GPU_PLACEMENT_UNSUPPORTED"})
                    report["item_code"] = items[0]["error_code"]
                elif mode == "cpu-failure":
                    items = client.call("job_items", path={"job_id": jid})["items"]
                    check(
                        terminal["state"] == "PARTIAL" and sorted(row[3] for row in refs) == ["cpu", "cuda:0"]
                    )
                    current = terminal["device_execution"]["current"]
                    check(
                        current["placement"] == "CPU_ONLY"
                        and current["fallback_reason"] == "MODEL_GPU_UNAVAILABLE"
                    )
                    notifications = [r["event"] for r in events(output / "native.jsonl")]
                    check(
                        notifications.count("injected_cpu_failure")
                        == notifications.count("injected_cuda_ep_failure")
                        == 1
                    )
                    report["item_errors"] = [
                        item["error_code"] for item in items if item["state"] == "FAILED"
                    ]
                    check(len(report["item_errors"]) == 1)
                else:
                    device = "cuda:0" if mode == "mixed" else "cpu"
                    check(
                        terminal["state"] == "SUCCEEDED"
                        and len(refs) == count
                        and {row[3] for row in refs} == {device}
                    )
                    if mode == "mixed":
                        check(terminal["device_execution"]["current"]["placement"] == "MIXED")
                        previous_calls = sum(event == "inference_start" for _, event in phases(trace))
                        check(previous_calls == count)
                        repeated = submit(client, output, profile, assets[:3])
                        done = wait_for(
                            lambda: job(client, repeated["job_id"]),
                            lambda row: row["state"] in TERMINAL,
                            health=health,
                        )
                        check(repeated["run_id"] != rid and repeated["job_id"] != jid)
                        check(done["state"] == "SUCCEEDED")
                        check(
                            read_refs(output, repeated["run_id"])
                            == [row for row in refs if row[0] in assets[:3]]
                        )
                        check(sum(event == "inference_start" for _, event in phases(trace)) == previous_calls)
                        report["same_recipe_cache_zero_inferences"] = True
                    report["publication"] = verified_publish(output, client, profile, assets, refs, health)

        if mode == "mixed":
            # The same catalog and inputs must produce separate CPU artifacts.
            # Reuse of the earlier CUDA outputs here would hide a bad recipe key.
            gpu_refs = {row[0]: row for row in refs}
            cpu_settings = settings.model_copy(update={"model_device_policy": "CPU_ONLY"})
            cpu_profile = write_profile(cpu_settings, output / "cpu-backend.toml")
            controller = RuntimeController()
            try:
                start_owned(controller, cpu_settings, cpu_profile)
                cpu_client = AgentClient(cpu_settings)
                wait_for(lambda: cpu_client.call("runtime"), lambda row: row["worker_online"], timeout=30)
                cpu_run = submit(cpu_client, output, profile, assets[:3])
                cpu_job = wait_for(
                    lambda: job(cpu_client, cpu_run["job_id"]),
                    lambda row: row["state"] in TERMINAL,
                )
                cpu_refs = read_refs(output, cpu_run["run_id"])
                check(cpu_job["state"] == "SUCCEEDED" and len(cpu_refs) == 3)
                check(cpu_job["device_execution"]["current"]["placement"] == "CPU_ONLY")
                check(all(row[3] == "cpu" and row[1:3] != gpu_refs[row[0]][1:3] for row in cpu_refs))
                check(read_refs(output, rid) == refs)
                report["same_catalog_cpu_recipe_refs"] = cpu_refs
                report["same_catalog_cpu_recipe"] = cpu_job["device_execution"]
            finally:
                report["cpu_comparison_cleanup"] = stop_owned(controller, cpu_settings)
        if mode == "fallback":
            controller = RuntimeController()
            try:
                start_owned(controller, settings, output / "backend.toml")
                client = AgentClient(settings)
                runtime = wait_for(
                    lambda: client.call("runtime"), lambda row: row["worker_online"], timeout=30
                )
                check(runtime["epoch"] != epoch)
                original = json.loads((output / "intent.json").read_text(encoding="utf-8"))
                check(stale_session_rejected(prior_url, original))
                replay = client.call("predict", body=original["body"], operation_key=original["key"])
                check(replay["job_id"] == jid and replay["run_id"] == rid)
                terminal = wait_for(
                    lambda: job(client, jid), lambda row: row["state"] in TERMINAL, timeout=60
                )
                refs = read_refs(output, rid)
                check(terminal["state"] == "SUCCEEDED" and terminal["attempts"] == 2)
                check(terminal["boot_epoch"] == runtime["epoch"] and set(before) <= set(refs))
                check(sorted(row[3] for row in refs) == ["cpu", "cpu", "cuda:0"])
                report["publication"] = verified_publish(output, client, profile, assets, refs)
                report.update(
                    prediction=terminal,
                    references=refs,
                    resumed_epoch=runtime["epoch"],
                    old_session_rejected=True,
                )
            finally:
                report["restart_cleanup"] = stop_owned(controller, settings)
            db = Database(settings.data_dir)
            try:
                backup(db, settings.data_dir, output / "backup-v6")
            finally:
                db.engine.dispose()
            restore(output / "backup-v6", output / "restored/data")
            check(read_refs(output / "restored", rid) == refs)
            report["restored_exact_references"] = len(refs)
        report["status"] = "PASS"
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc), error_code=getattr(exc, "code", None))
        raise
    finally:
        atomic_report(output / "wd-service.json", report)


def verified_publish(output, client, profile, assets, refs, health=lambda: None):
    accepted = publish(client, profile, assets)
    finished = wait_for(
        lambda: job(client, accepted["job_id"]), lambda row: row["state"] in TERMINAL, health=health
    )
    check(finished["state"] == "SUCCEEDED")
    return verify_publication(output, finished["job_id"], refs, client.call("projection_readiness"))


def legacy_refs(output, profile):
    database = output / "data/db/pvi.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(
            """SELECT a.asset_id,p.prediction_id,p.checksum,'cpu'
            FROM tag_prediction_assignments a JOIN tag_prediction_artifacts p ON p.prediction_id=a.prediction_id
            WHERE a.profile_id=? AND a.state='READY' AND p.execution_recipe_id IS NULL
            ORDER BY a.asset_id""",
            (profile["profile_id"],),
        ).fetchall()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("manifest", "fixture", "output"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument(
        "--mode",
        choices=("mixed", "strict", "fallback", "cancel", "cpu-failure", "unavailable"),
        required=True,
    )
    args = parser.parse_args()
    run(args.manifest.resolve(), args.fixture.resolve(), args.output.resolve(), args.mode)
