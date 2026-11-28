"""Terminate or stop an owned PixAI worker in an observed native execution window."""

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from pvi_core.platform.adapters.database import Database
from pvi_core.platform.adapters.maintenance import backup, restore
from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_service import TERMINAL, job, publish, resources, service, wait_for
from scripts.probe_pixai_g3 import prepare, read_refs, submit, verify_publication
from scripts.run_agent_host_acceptance import start_owned, stop_owned
from scripts.tagger_probe_support import atomic_report
from services.agent.client import AgentClient
from services.desktop.runtime_controller import RuntimeController


def events(path):
    if not path.exists():
        return []
    raw = path.read_bytes()
    return [json.loads(line) for line in raw.splitlines(keepends=True) if line.endswith(b"\n")]


def owned_worker(root, event, data_dir):
    worker = next((p for p in root.children(recursive=True) if p.pid == event["pid"]), None)
    if worker is None:
        raise RuntimeError("native observer is not a descendant of the current supervisor")
    identity = next(
        (
            r
            for r in events(data_dir.parent / "native.jsonl")
            if r["event"] == "worker" and r["pid"] == worker.pid
        ),
        None,
    )
    args = worker.cmdline()
    if (
        not identity
        or worker.create_time() != identity["created"]
        or "services.worker.entry" not in args
        or str(data_dir / "runtime/resolved.json") not in args
    ):
        raise RuntimeError("observer identity does not match the owned worker")
    return worker, identity


def observe_window(output, control, settings, mode, health, *, armed=None):
    target = "gpu_pending" if mode == "N1" else "cpu_op_enter"
    cursor = output / "native.jsonl"
    deadline = time.perf_counter() + 120
    worker, identity = armed or (None, None)
    previous = None
    while time.perf_counter() < deadline:
        health()
        rows = events(cursor)
        marker = rows[-1] if rows else {}
        if sum(row["event"] == "infer_exit" for row in rows) >= (8 if armed else 3 if mode == "N1" else 4):
            break
        if marker.get("event") == target:
            if worker is None:
                worker, identity = owned_worker(control["root"], marker, settings.data_dir)
            if marker["pid"] != worker.pid:
                raise RuntimeError("native marker is from a different worker")
            if time.perf_counter() - marker["ts"] <= 0.2 and worker.is_running():
                if mode == "N1" and time.perf_counter() - marker["ts"] <= 0.02:
                    return worker, identity, marker, None
                if mode == "N3" and marker["op"] == "linear" and time.perf_counter() - marker["ts"] <= 0.06:
                    return worker, identity, marker, None
                if mode != "N2":
                    time.sleep(0.001)
                    continue
                native_thread = next(
                    (thread for thread in worker.threads() if thread.id == marker.get("tid")), None
                )
                if native_thread is not None:
                    cpu = native_thread.user_time + native_thread.system_time
                    if (
                        previous
                        and previous[0] == marker
                        and cpu > previous[1]
                        and events(cursor)[-1] == marker
                    ):
                        return worker, identity, marker, cpu - previous[1]
                    previous = (marker, cpu)
        time.sleep(0.001)
    raise RuntimeError(f"{mode} native execution window was not observed")


def stale_session_rejected(prior_url, intent):
    url = urllib.parse.urlsplit(prior_url)
    token = urllib.parse.parse_qs(url.fragment)["token"][0]
    request = urllib.request.Request(
        f"{url.scheme}://{url.netloc}/api/tags/prediction-runs",
        data=json.dumps(intent["body"]).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Idempotency-Key": intent["key"],
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=3):
            return False
    except urllib.error.HTTPError as exc:
        return exc.code == 401


def run(manifest, fixture, output, mode):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "mode": mode}
    gpu = mode in {"N1", "N1-EXIT"}
    try:
        report["background_gpu_mib"] = gpu_mib()
        if report["background_gpu_mib"] > 2048:
            raise RuntimeError("GPU background exceeds frozen start budget")
        source, frozen = prepare(fixture, output, 3)
        report.update(manifest_sha256=file_hash(manifest), samples=frozen)
        control = {}
        with service(
            output, manifest, frozen, source, "pixai", g3_mode=mode, device_policy="AUTO", control=control
        ) as (settings, client, assets, _jid, profile, health, _trace):
            prior_epoch = client.call("runtime")["epoch"]
            prior_url = control["controller"].probe(settings)["url"]
            if mode == "N1-EXIT":
                identities = events(output / "native.jsonl")
                worker, identity = owned_worker(control["root"], identities[0], settings.data_dir)
                with ThreadPoolExecutor(1) as executor:
                    exiting = executor.submit(worker.wait, timeout=35)
                    submitted = submit(client, output, profile, assets)
                    report["worker_exit_code"] = exiting.result()
                marker = next(
                    row
                    for row in reversed(events(output / "native.jsonl"))
                    if row["event"] == "gpu_exit_candidate"
                )
            else:
                submitted = submit(client, output, profile, assets)
            jid, rid = submitted["job_id"], submitted["run_id"]
            report.update(run_id=rid, prior_job=jid, old_epoch=prior_epoch)
            # The observer starts only on the second GPU inference or after the real switch.
            if mode == "N1-EXIT":
                if report["worker_exit_code"] != marker["exit_code"] or marker["pid"] != worker.pid:
                    raise RuntimeError("worker did not exit immediately after the final pending CUDA query")
                cpu_delta = None
            else:
                worker, identity, marker, cpu_delta = observe_window(output, control, settings, mode, health)
            signal = time.perf_counter()
            if mode == "N3":
                # Keep sampling through the native return until the owned supervisor exits.
                (output / "sampler.parent-exit-allowed").touch()
                control["intentional_stop"] = True
                with ThreadPoolExecutor(1) as executor:
                    stopping = executor.submit(control["controller"].stop, settings)
                    deadline = time.perf_counter() + 10
                    last_absent = signal
                    while not (settings.data_dir / "runtime/stop.request").exists():
                        last_absent = time.perf_counter()
                        if time.perf_counter() >= deadline:
                            raise RuntimeError("stop request was not observed")
                        time.sleep(0.001)
                    report["stop_request_last_absent_ts"] = last_absent
                    report["stop_request_observed_ts"] = time.perf_counter()
                    report["requested_stop"] = stopping.result()
            elif mode != "N1-EXIT":
                worker.kill()
                worker.wait(timeout=15)
            report["interruption"] = {
                "exit_observed_ts" if mode == "N1-EXIT" else "signal_ts": signal,
                "marker": marker,
                "cpu_time_delta": cpu_delta,
                "worker_identity": identity,
                "worker_exited": not worker.is_running(),
            }
            before = read_refs(output, rid)
            report["references_before_restart"] = before
            after_marker = [r for r in events(output / "native.jsonl") if r["ts"] > marker["ts"]]
            completion_name = "gpu_complete" if gpu else "cpu_op_exit"
            completion = next(
                (r for r in after_marker if r["event"] == completion_name and r["op_id"] == marker["op_id"]),
                None,
            )
            report["native_completion"] = completion
            if mode == "N3":
                # A following native operator is valid too, provided its
                # measured interval contains both stop-request bounds.
                timeline = events(output / "native.jsonl")
                exits = {(x["pid"], x["op_id"]): x for x in timeline if x["event"] == "cpu_op_exit"}
                for entry in timeline:
                    if entry["event"] != "cpu_op_enter" or entry["ts"] < marker["ts"]:
                        continue
                    exit_event = exits.get((entry["pid"], entry["op_id"]))
                    if (
                        exit_event
                        and entry["ts"] < report["stop_request_last_absent_ts"]
                        and exit_event["ts"] > report["stop_request_observed_ts"]
                    ):
                        report["stop_inside_native"] = {"enter": entry, "exit": exit_event}
                        break
            if (
                (mode != "N3" and completion is not None)
                or not report["interruption"]["worker_exited"]
                or (mode == "N3" and "stop_inside_native" not in report)
                or sorted(row[3] for row in before) != (["cuda:0"] if gpu else ["cpu", "cuda:0"])
            ):
                raise RuntimeError("native overlap or unchanged committed-reference evidence did not hold")

        # Start from the frozen persisted database. The observer is detached by service().
        controller = RuntimeController()
        sampler = None
        resumed = output / "resumed-sampling"
        resumed.mkdir()
        try:
            started = time.perf_counter()
            start_owned(controller, settings, output / "backend.toml")
            sampler = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "scripts.b3d_service_sampler",
                    str(resumed),
                    str(controller.child.pid),
                    "pixai",
                ]
            )

            def resume_health():
                if sampler.poll() is not None or (resumed / "sampler.fault").exists():
                    raise RuntimeError("restart resource sampling failed")

            client = AgentClient(settings)
            current = wait_for(
                lambda: client.call("runtime"), lambda r: r["worker_online"], timeout=20, health=resume_health
            )
            if current["epoch"] == prior_epoch:
                raise RuntimeError("runtime epoch did not rotate")
            report["new_epoch"] = current["epoch"]
            intent = json.loads((output / "intent.json").read_text(encoding="utf-8"))
            report["old_session_rejected"] = stale_session_rejected(prior_url, intent)
            if not report["old_session_rejected"]:
                raise RuntimeError("old session still authenticates after restart")
            report["reconnect_seconds"] = time.perf_counter() - started
            original = client.call("predict", body=intent["body"], operation_key=intent["key"])
            if original["job_id"] != jid or original["run_id"] != rid:
                raise RuntimeError("original receipt did not replay")
            observed = job(client, jid)
            report["original_job_after_restart"] = observed
            if mode == "N3" and observed["state"] == "CANCELLED":
                retry = uuid4().hex
                atomic_report(output / "retry-intent.json", {"key": retry, "job_id": jid})
                jid = client.call("retry_job", path={"job_id": jid}, body={}, operation_key=retry)["job_id"]
            done = wait_for(
                lambda: job(client, jid), lambda r: r["state"] in TERMINAL, timeout=120, health=resume_health
            )
            refs = read_refs(output, rid)
            if (
                done["state"] != "SUCCEEDED"
                or done["boot_epoch"] != current["epoch"]
                or len(refs) != 3
                or not set(before) <= set(refs)
            ):
                raise RuntimeError("original run/reference recovery failed")
            if mode != "N3" and done["attempts"] < 2:
                raise RuntimeError("the interrupted job was not reclaimed")
            expected = ["cuda:0"] * 3 if gpu else ["cpu", "cpu", "cuda:0"]
            if sorted(row[3] for row in refs) != sorted(expected):
                raise RuntimeError("recovery did not honor the persisted device choice")
            publication = publish(client, profile, assets)
            terminal = wait_for(
                lambda: job(client, publication["job_id"]),
                lambda r: r["state"] in TERMINAL,
                health=resume_health,
            )
            readiness = client.call("projection_readiness")
            if terminal["state"] != "SUCCEEDED" or not readiness["current"]:
                raise RuntimeError("recovery publication not current")
            report["publication"] = verify_publication(output, terminal["job_id"], refs, readiness)
            report.update(
                recovered_job=done,
                references=refs,
                publication_job=terminal["job_id"],
                restart_to_current_seconds=time.perf_counter() - started,
            )
        finally:
            try:
                if sampler is not None:
                    (resumed / "sampler.stop").touch()
                    report["restart_sampler_exit"] = sampler.wait(timeout=8)
            finally:
                report["restart_cleanup"] = stop_owned(controller, settings)
        if report["restart_sampler_exit"] != 0:
            raise RuntimeError("restart resource sampler did not exit cleanly")
        report["resources_before_restart"] = resources(output, "pixai")
        report["resources_after_restart"] = resources(resumed, "pixai")
        if not all(report[key]["pass"] for key in ("resources_before_restart", "resources_after_restart")):
            raise RuntimeError("restart resource evidence failed the fixed budget")
        if report["restart_cleanup"]["state"] != "STOPPED" or any(
            file_hash(source / f) != v["sha256"] for f, v in frozen.items()
        ):
            raise RuntimeError("cleanup or sample identity failed")
        if mode == "N2":
            store = Database(settings.data_dir)
            try:
                backup(store, settings.data_dir, output / "backup-v6")
            finally:
                store.engine.dispose()
            restore(output / "backup-v6", output / "restored/data")
            if read_refs(output / "restored", rid) != refs:
                raise RuntimeError("restore changed completed predictions")
            report["offline_restore"] = verify_publication(
                output / "restored", terminal["job_id"], refs, readiness
            )
        report["status"] = "PASS"
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc), error_code=getattr(exc, "code", None))
        raise
    finally:
        atomic_report(output / "g3-interrupt-report.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("manifest", "fixture", "output"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument("--mode", choices=("N1", "N1-EXIT", "N2", "N3"), required=True)
    args = parser.parse_args()
    run(args.manifest.resolve(), args.fixture.resolve(), args.output.resolve(), args.mode)
