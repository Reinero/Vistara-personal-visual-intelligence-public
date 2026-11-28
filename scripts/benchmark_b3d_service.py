"""Run the approved B3d P0 workload against a disposable production service."""

import argparse
import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from importlib.metadata import version
from pathlib import Path
from threading import Event
from uuid import uuid4

import psutil
from PIL import Image, ImageDraw

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.maintenance import restore
from pvi_core.platform.config import Settings
from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib
from scripts.benchmark_b3d_models import SIZES
from scripts.run_agent_host_acceptance import start_owned, stop_owned
from scripts.tagger_probe_support import atomic_report
from services.agent.client import AgentClient
from services.desktop.runtime_controller import RuntimeController, write_profile

TERMINAL = {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}
OPERATIONS = ("search", "thumbnail", "job")
BUDGET = {
    "query_p95": 3,
    "thumbnail_p95": 1,
    "job_p95": 1,
    "request": 5,
    "miss_rate": 0.05,
    "slot": 0.5,
    "min_calls": 100,
    "wd_rss_gib": 4,
    "pixai_rss_gib": 10,
    "gpu_mib": 6144,
    "rss_gap": 0.25,
    "gpu_gap": 2,
    "cancel_response": 1,
    "cancel_terminal": {"queued": 3, "load": 60, "inference": 10},
}


def samples(path):
    path.mkdir()
    result = {}
    for group, (width, height) in enumerate(SIZES):
        for index in range(16):
            image = Image.new(
                "RGBA" if index < 4 else "RGB", (width, height), (30 + index * 10, 55 + group * 17, 110)
            )
            draw = ImageDraw.Draw(image)
            draw.rectangle((width // 6, height // 5, width // 2, height * 4 // 5), fill="orange")
            draw.ellipse((width // 3, height // 4, width * 5 // 6, height * 3 // 4), fill="skyblue")
            if index < 4:
                draw.rectangle((0, 0, width // 5, height // 4), fill=(0, 0, 0, 0))
            draw.text((30, 30), f"B3d {group}-{index}", fill="white")
            file = path / f"{group}-{index:02}.png"
            image.save(file)
            result[file.name] = {"sha256": file_hash(file), "dimensions": [width, height], "mode": image.mode}
    if len({x["sha256"] for x in result.values()}) != 128:
        raise RuntimeError("sample identities overlap")
    return result


def wait_for(fn, ready, timeout=150, health=lambda: None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        health()
        value = fn()
        if ready(value):
            return value
        time.sleep(0.1)
    raise TimeoutError("expected service state was not observed")


def write(client, operation, body, **kwargs):
    return client.call(operation, body=body, operation_key=uuid4().hex, **kwargs)


def page_items(client, operation, *, path, query=None):
    cursor, seen = None, set()
    while True:
        page = client.call(
            operation,
            path=path,
            query={
                **(query or {}),
                "limit": 200,
                **({"cursor": cursor} if cursor is not None else {}),
            },
        )
        yield from page["items"]
        cursor = page["next_cursor"]
        if cursor is None:
            return
        if cursor in seen:
            raise RuntimeError(f"repeated cursor in {operation}")
        seen.add(cursor)


def import_assets(client, source, expected, *, recursive=False):
    library = write(client, "register_library", {"root": str(source), "display_name": "B3d fixtures"})
    prep = write(
        client,
        "prepare_import",
        {
            "library_id": library["library_id"],
            "expected_library_revision": library["revision"],
            "selection": {
                "include": [{"relative_path": "", "kind": "DIRECTORY", "recursive": recursive}],
                **({"filters": {"extensions": ["png"]}} if recursive else {}),
            },
        },
    )
    path = {"preparation_id": prep["preparation_id"]}
    prepared = wait_for(
        lambda: client.call("preparation", path=path),
        lambda x: x["state"] == "READY",
        timeout=600 if recursive else 150,
    )
    if recursive:
        verify_import_inventory(page_items(client, "preparation_items", path=path), expected)
    batch = write(
        client,
        "accept_import",
        {
            **path,
            "expected_revision": prepared["revision"],
            "manifest_hash": prepared["manifest_hash"],
            "mode": "IMPORT_ONLY",
        },
    )
    bid = {"batch_id": batch["batch_id"]}
    state = wait_for(
        lambda: client.call("batch", path=bid),
        lambda x: x["ingest_state"] in TERMINAL,
        timeout=600 if recursive else 150,
    )
    assets = list(page_items(client, "batch_items", path=bid, query={"view": "assets"}))
    if recursive:
        files = list(page_items(client, "batch_items", path=bid, query={"view": "files"}))
        verify_import_inventory(files, expected)
        if any(row["state"] != "SUCCEEDED" for row in files):
            raise RuntimeError("recursive import file coverage differs from frozen inventory")
    by_hash = {asset["sha256"]: asset["asset_id"] for asset in assets}
    if state["ingest_state"] != "SUCCEEDED" or set(by_hash) != {x["sha256"] for x in expected.values()}:
        raise RuntimeError("import did not produce the frozen asset set")
    return [by_hash[x["sha256"]] for x in expected.values()], state["job_id"]


def verify_import_inventory(rows, expected):
    actual = {}
    for row in rows:
        path = row["relative_path"]
        if path in actual:
            raise RuntimeError("duplicate relative path in frozen import")
        actual[path] = {"sha256": row["sha256"], "bytes": row["size"]}
    if actual != expected:
        raise RuntimeError("recursive import differs from frozen path, size or SHA-256")


def profile_for(client, fingerprint, manifest, vocabulary_version="b3d-v1"):
    write(
        client,
        "create_vocabulary",
        {
            "version": vocabulary_version,
            "namespace": "b3d",
            "label_manifest_hash": manifest["labels"]["sha256"],
            "mappings": {},
        },
    )
    return write(
        client,
        "create_profile",
        {
            "tagger_fingerprint": fingerprint,
            "vocabulary_pack_version": vocabulary_version,
            "policy": {
                "thresholds": manifest["default_thresholds"],
                "enabled_categories": sorted(
                    set(manifest["default_thresholds"]) - {"artist", "meta", "provenance"}
                ),
                "mutual_exclusions": [],
                "margin": 0.05,
            },
        },
    )


def predict(client, profile, ids):
    preview = client.call("preview_prediction", body={"profile_id": profile["profile_id"], "asset_ids": ids})
    return write(
        client,
        "predict",
        {
            "profile_id": profile["profile_id"],
            "selection_id": preview["selection_id"],
            "expected_catalog_revision": preview["catalog_revision"],
        },
    )


def job(client, jid):
    return client.call("job", path={"job_id": jid})


def results(client, jid):
    return client.call("job_items", path={"job_id": jid}, query={"limit": 200})["items"]


def read_load(settings, directory, id_for_job, thumbnails, stop, epoch, client_index):
    client = AgentClient(settings)
    slot = epoch + client_index * 0.25
    index = client_index
    with (directory / f"requests-{client_index}.jsonl").open("x", encoding="utf-8", buffering=1) as stream:
        while not stop.wait(max(0, slot - time.monotonic())):
            operation = OPERATIONS[index % len(OPERATIONS)]
            started = time.monotonic()
            row = {"scheduled": slot, "start": started, "operation": operation}
            if started >= slot + BUDGET["slot"]:
                row["outcome"] = "MISSED"
            else:
                try:
                    if operation == "search":
                        response = client.call(operation, body={"filters": {}, "limit": 20})
                        if len(response["items"]) != 20:
                            raise RuntimeError("unexpected search page size")
                    elif operation == "thumbnail":
                        client.thumbnail(thumbnails[index % len(thumbnails)])
                    else:
                        job(client, id_for_job[0])
                    row["outcome"] = (
                        "OK" if time.monotonic() - started <= BUDGET["request"] else "TIME_BUDGET"
                    )
                except Exception as exc:
                    row.update(outcome="ERROR", code=getattr(exc, "code", type(exc).__name__))
            row["end"] = time.monotonic()
            print(json.dumps(row), file=stream)
            slot += BUDGET["slot"]
            index += 1


def json_lines(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def request_metrics(rows, start, end):
    selected = [row for row in rows if start <= row["scheduled"] < end and row["start"] < end]
    missed = sum(row["outcome"] == "MISSED" for row in selected)
    errors = sum(row["outcome"] not in {"OK", "MISSED"} for row in selected)
    metrics = {"missed": missed, "errors": errors, "slots": len(selected), "latencies": {}}
    for name in OPERATIONS:
        metrics["latencies"][name] = sorted(
            row["end"] - row["start"]
            for row in selected
            if row["operation"] == name and row["outcome"] == "OK"
        )
    return metrics


def summarize_requests(metrics, minimum):
    values = {name: sorted(v for run in metrics for v in run["latencies"][name]) for name in OPERATIONS}
    limits = {"search": BUDGET["query_p95"], "thumbnail": BUDGET["thumbnail_p95"], "job": BUDGET["job_p95"]}
    endpoints = {
        name: {"count": len(vals), "p95": vals[math.ceil(0.95 * len(vals)) - 1] if vals else None}
        for name, vals in values.items()
    }
    slots = sum(x["slots"] for x in metrics)
    missed = sum(x["missed"] for x in metrics)
    errors = sum(x["errors"] for x in metrics)
    passed = bool(
        slots
        and missed / slots <= BUDGET["miss_rate"]
        and not errors
        and all(v["count"] >= minimum and v["p95"] <= limits[name] for name, v in endpoints.items())
    )
    return {"endpoints": endpoints, "slots": slots, "missed": missed, "errors": errors, "pass": passed}


@contextmanager
def service(
    directory,
    manifest,
    expected,
    source,
    model,
    additional_manifest=None,
    *,
    device_policy="FIXED",
    inject_after_gpu=None,
    g3_mode=None,
    control=None,
    wd_allow_mixed_cuda=False,
    wd_fault=None,
    sample_gpu=False,
    model_inputs_enabled=False,
    seed=None,
    cache_source=None,
    sampler_above_normal=False,
    sampler_high_priority=False,
    rss_timing=False,
    gpu_uuid=None,
    resume=None,
    model_processes=None,
    managed_fault=False,
    managed_trace=False,
    recursive_import=False,
):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(
        data_dir=resume[0] if resume is not None else directory / "data",
        api={"port": port},
        model_device_policy=device_policy,
        wd_allow_mixed_cuda=wd_allow_mixed_cuda,
        model_processes=model_processes or {},
        model_inputs={"enabled": model_inputs_enabled},
        modules={
            "taxonomy": True,
            "vision_tagger": True,
            "evaluation_annotation": False,
            "evaluation_compute": False,
        },
    )
    config = write_profile(settings, directory / "backend.toml")
    if resume is not None:
        _, aids, job_id, profile = resume
    elif seed is not None:
        package, aids, job_id, profile = seed
        restore(package, settings.data_dir)
        if cache_source is not None:
            shutil.copytree(cache_source, settings.data_dir / "model-input-cache")
    else:
        container = build(settings, initialize=True)
        try:
            registered = container.taggers.register(manifest)
            if additional_manifest is not None:
                container.taggers.register(additional_manifest)
        finally:
            container.store.engine.dispose()
    controller = RuntimeController()
    sampler = None
    service_root = None
    failure = None
    trace = directory / "worker-phases.txt"
    shim = directory / "observer"
    shim.mkdir()
    (shim / "sitecustomize.py").write_text(
        "import sys\nif 'services.worker.entry' in sys.orig_argv:\n"
        f"    sys.stderr = open({str(directory / 'worker-stderr.log')!r}, 'a', encoding='utf-8', buffering=1)\n"
        "    import faulthandler\n    faulthandler.enable(file=sys.stderr)\n"
        "    from scripts.b3d_worker_trace import install\n"
        f"    install({str(trace)!r}, inject_after_gpu={inject_after_gpu!r}, cache_trace={model_inputs_enabled!r})\n"
        + (
            "    from scripts.g3_native_observer import install as observe\n"
            f"    observe({str(directory / 'native.jsonl')!r}, {g3_mode!r})\n"
            if g3_mode
            else ""
        )
        + (
            f"    from scripts.probe_wd_service import install_fault\n    install_fault({str(directory)!r}, {wd_fault!r})\n"
            if wd_fault
            else ""
        )
        + (
            "    from scripts.probe_model_process_recovery import install_fault_probe\n"
            "    install_fault_probe()\n"
            if managed_fault
            else ""
        )
        + (
            "    from scripts.probe_b3d_dual_source import install_managed_trace\n"
            f"    install_managed_trace({str(directory / 'managed-lifetimes.jsonl')!r})\n"
            if managed_trace
            else ""
        ),
        encoding="utf-8",
    )
    previous = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = os.pathsep.join(
        [str(shim), str(Path.cwd()), *([previous] if previous else [])]
    )
    try:
        start_owned(controller, settings, config)
        service_root = psutil.Process(controller.child.pid)
        sampler = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "scripts.b3d_service_sampler",
                str(directory),
                str(controller.child.pid),
                "pixai" if sample_gpu else model,
                *(["--above-normal"] if sampler_above_normal else []),
                *(["--high-priority"] if sampler_high_priority else []),
                *(["--rss-timing"] if rss_timing else []),
                *([f"--gpu-uuid={gpu_uuid}"] if gpu_uuid else []),
            ],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if control is not None:
            control.update(controller=controller, root=service_root)

        def health():
            if sampler.poll() is not None or (directory / "sampler.fault").exists():
                raise RuntimeError("resource sampler exited or exceeded a stop line")

        client = AgentClient(settings)
        wait_for(lambda: client.call("runtime"), lambda x: x["worker_online"], timeout=20, health=health)
        if seed is None and resume is None:
            aids, job_id = import_assets(client, source, expected, recursive=recursive_import)
            profile = profile_for(
                client, registered["fingerprint"], json.loads(manifest.read_text(encoding="utf-8"))
            )
        yield settings, client, aids, job_id, profile, health, trace
        if not (control and control.get("intentional_stop")):
            health()
    except BaseException as exc:
        failure = exc
        raise
    finally:
        if previous is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = previous
        cleanup = {}
        if sampler is not None:
            (directory / "sampler.stop").touch()
            try:
                cleanup["sampler_exit"] = sampler.wait(timeout=8)
            except subprocess.TimeoutExpired:
                sampler.kill()
                cleanup["sampler_exit"] = sampler.wait(timeout=4)
        try:
            cleanup.update(stop_owned(controller, settings))
        except Exception as exc:
            cleanup.update(state="STOP_FAILED", code=getattr(exc, "code", type(exc).__name__))
            if service_root and service_root.is_running():
                owned = [*service_root.children(recursive=True), service_root]
                for process in reversed(owned):
                    try:
                        process.terminate()
                    except psutil.NoSuchProcess:
                        pass
                _, alive = psutil.wait_procs(owned, timeout=5)
                cleanup["forced_cleanup_remaining"] = [p.pid for p in alive]
        atomic_report(directory / "cleanup.json", cleanup)
        if cleanup["state"] != "STOPPED" or cleanup.get("sampler_exit", 0):
            if failure is None:
                raise RuntimeError("benchmark cleanup failed; see cleanup.json")


def publish(client, profile, ids):
    source_set = write(
        client,
        "create_source_set",
        {
            "format_version": 1,
            "aggregation_version": 1,
            "conflict_groups": [],
            "members": [{"source_id": profile["model_source_id"], "profile_id": profile["profile_id"]}],
        },
    )
    path = {"source_set_id": source_set["source_set_id"]}
    preview = client.call("preview_source_set", path=path, body={"asset_ids": ids})
    return write(
        client,
        "activate_source_set",
        {
            "selection_id": preview["selection_id"],
            "expected_activation_revision": preview["activation_revision"],
            "expected_projection_id": preview["expected_projection_id"],
            "confirm_partial": False,
        },
        path=path,
    )


def observe_job(client, jid, health, *, read_errors=None, timeout=150):
    running = None
    began = time.monotonic()

    def poll():
        nonlocal running
        try:
            value = job(client, jid)
            online = value["state"] in TERMINAL or client.call("runtime")["worker_online"]
        except PVIError as exc:
            if read_errors is None or exc.code != "AGENT_READ_FAILED" or len(read_errors) >= 3:
                raise
            read_errors.append(
                {
                    "job_id": jid,
                    "time": time.monotonic(),
                    "code": exc.code,
                    "cause": type(exc.__cause__).__name__,
                }
            )
            return {}
        if value["state"] == "RUNNING" and running is None:
            running = time.monotonic()
        if not online:
            raise RuntimeError(f"worker went offline while job {jid} was {value['state']}")
        return value

    result = wait_for(poll, lambda row: row.get("state") in TERMINAL, timeout=timeout, health=health)
    return {
        "id": jid,
        "submitted_observed": began,
        "running_observed": running,
        "terminal_observed": time.monotonic(),
        "result": result,
    }


def busy_round(directory, manifest, expected, source, model, idle):
    with service(directory, manifest, expected, source, model) as (
        settings,
        client,
        aids,
        jid,
        profile,
        health,
        trace,
    ):
        stop = Event()
        job_pointer = [jid]
        epoch = time.monotonic() + 0.5
        with ThreadPoolExecutor(2) as pool:
            consumers = [
                pool.submit(read_load, settings, directory, job_pointer, aids, stop, epoch, n)
                for n in range(2)
            ]
            try:
                idle_window = None
                if idle:
                    time.sleep(10.5)
                    idle_start = time.monotonic()
                    wait_for(time.monotonic, lambda now: now >= idle_start + 90, timeout=92, health=health)
                    idle_window = [idle_start, idle_start + 90]
                run = predict(client, profile, aids)
                job_pointer[0] = run["job_id"]
                measured = observe_job(client, run["job_id"], health)
                records = results(client, run["job_id"])
                if measured["result"]["state"] != "SUCCEEDED" or {
                    x["asset_id"] for x in records if x["state"] == "SUCCEEDED"
                } != set(aids):
                    raise RuntimeError("prediction did not finish all 128 assets")
                publication = publish(client, profile, aids)
                job_pointer[0] = publication["job_id"]
                published = observe_job(client, publication["job_id"], health)
                if (
                    published["result"]["state"] != "SUCCEEDED"
                    or not client.call("projection_readiness")["current"]
                ):
                    raise RuntimeError("publication did not become current")
                if not trace.is_file() or trace.read_text().count("inference_end") != 128:
                    raise RuntimeError("worker phase trace does not show 128 real inferences")
                time.sleep(10)
            finally:
                stop.set()
                for future in consumers:
                    future.result()
    rows = [row for i in range(2) for row in json_lines(directory / f"requests-{i}.jsonl")]
    windows = [
        (item["running_observed"], item["terminal_observed"])
        for item in (measured, published)
        if item["running_observed"] is not None
    ]
    return {
        "prediction": measured,
        "publication": published,
        "inference_count": 128,
        "idle": request_metrics(rows, *idle_window) if idle_window else None,
        "busy": [request_metrics(rows, *window) for window in windows],
        "resource": resources(directory, model),
    }


def resources(directory, model, *, sample_gpu=False, gpu_limit_mib=BUDGET["gpu_mib"]):
    require_gpu = sample_gpu or model == "pixai"
    rows = json_lines(directory / "rss.jsonl")
    gpu = json_lines(directory / "gpu.jsonl") if require_gpu else []
    return resource_metrics(rows, gpu, model, require_gpu=require_gpu, gpu_limit_mib=gpu_limit_mib)


def resource_metrics(rows, gpu, model, *, require_gpu=True, gpu_limit_mib=BUDGET["gpu_mib"]):
    peak = max((sum(p[2] for p in row["processes"]) for row in rows), default=0)
    identities = {tuple(p[:2]) for row in rows for p in row["processes"]}
    rss_gap = max((b["time"] - a["time"] for a, b in zip(rows, rows[1:])), default=0)
    gpu_gap = max((b["time"] - a["time"] for a, b in zip(gpu, gpu[1:])), default=0)
    gpu_peak = max((r["mib"] for r in gpu), default=None)
    rss_limit_bytes = BUDGET[f"{model}_rss_gib"] * 2**30
    return {
        "tree_peak_bytes": peak,
        "rss_limit_bytes": rss_limit_bytes,
        "gpu_peak_mib": gpu_peak,
        "rss_gap": rss_gap,
        "gpu_gap": gpu_gap,
        "rss_samples": len(rows),
        "gpu_samples": len(gpu),
        "process_identities": sorted(identities),
        "system_peak_by_process": {
            str(pid): max(p[3] or 0 for row in rows for p in row["processes"] if p[0] == pid)
            for pid in {i[0] for i in identities}
        },
        "pass": len(rows) >= 2
        and len(identities) >= 2
        and rss_gap <= BUDGET["rss_gap"]
        and peak <= rss_limit_bytes
        and (not require_gpu or len(gpu) >= 2 and gpu_peak <= gpu_limit_mib and gpu_gap <= BUDGET["gpu_gap"]),
    }


def sample_coverage(directory, worker_pid, start, end):
    rss = [
        row["time"]
        for row in json_lines(directory / "rss.jsonl")
        if any(pid == worker_pid for pid, *_ in row["processes"])
    ]
    gpu = [row["time"] for row in json_lines(directory / "gpu.jsonl")]
    cleanup = json.loads((directory / "cleanup.json").read_text(encoding="utf-8"))
    return (
        bool(rss and gpu)
        and rss[0] <= start <= end <= rss[-1]
        and gpu[0] <= start <= end <= gpu[-1]
        and cleanup["state"] == "STOPPED"
        and cleanup["sampler_exit"] == 0
    )


def phases(trace):
    if not trace.exists():
        return []
    return [
        (float(when), event)
        for when, event in (line.split() for line in trace.read_text(encoding="utf-8").splitlines())
    ]


def cancel(client, jid, phase, trace, health):
    issued = time.monotonic()
    reply = write(client, "cancel_job", {}, path={"job_id": jid})
    acknowledged = time.monotonic()
    initial_items = results(client, jid)
    terminal = wait_for(lambda: job(client, jid), lambda x: x["state"] in TERMINAL, timeout=90, health=health)
    ended = time.monotonic()
    terminal_items = results(client, jid)
    events = phases(trace)
    before_issue = [event for when, event in events if when <= issued]
    if phase == "queued":
        phase_observed = reply["state"] == "CANCELLED" and not terminal_items
    else:
        phase_observed = bool(
            before_issue and before_issue[-1] == phase + "_start" and reply["state"] == "RUNNING"
        )
    return {
        "job_id": jid,
        "phase": phase,
        "phase_observed": phase_observed,
        "issued": issued,
        "acknowledged": acknowledged,
        "terminal_observed": ended,
        "response_seconds": acknowledged - issued,
        "terminal_seconds": ended - issued,
        "terminal_state": terminal["state"],
        "item_count_at_ack_observation": len(initial_items),
        "item_count_at_terminal": len(terminal_items),
        "pass": phase_observed
        and terminal["state"] == "CANCELLED"
        and initial_items == terminal_items
        and acknowledged - issued <= BUDGET["cancel_response"]
        and ended - issued <= BUDGET["cancel_terminal"][phase],
    }


def wait_phase(trace, event, health, after=0):
    return wait_for(
        lambda: phases(trace),
        lambda rows: rows and rows[-1][0] > after and rows[-1][1] == event,
        timeout=90,
        health=health,
    )


def cancel_round(directory, manifest, expected, source, model):
    with service(directory, manifest, expected, source, model) as (
        _,
        client,
        aids,
        _,
        profile,
        health,
        trace,
    ):
        # Queue the second job while the first owns the worker. Disjoint selections keep scope checks active.
        loading = predict(client, profile, aids[:24])["job_id"]
        wait_phase(trace, "load_start", health)
        queued = predict(client, profile, aids[24:32])["job_id"]
        queued_before = job(client, queued)["state"]
        queue_check = cancel(client, queued, "queued", trace, health)
        queue_check["state_before_cancel"] = queued_before
        queue_check["pass"] &= queued_before == "QUEUED"
        load_check = cancel(client, loading, "load", trace, health)
        load_check["pass"] &= load_check["item_count_at_terminal"] == 0
        mid = predict(client, profile, aids[48:96])["job_id"]
        wait_for(lambda: results(client, mid), bool, timeout=100, health=health)
        committed_before_cancel = len(results(client, mid))
        wait_phase(trace, "inference_start", health, after=load_check["terminal_observed"])
        mid_check = cancel(client, mid, "inference", trace, health)
        mid_check["committed_before_cancel"] = committed_before_cancel
        mid_check["pass"] &= 0 < committed_before_cancel <= mid_check["item_count_at_terminal"] < 48
        recovery = write(client, "retry_job", {}, path={"job_id": mid})
        observed = observe_job(client, recovery["job_id"], health)
        items = results(client, recovery["job_id"])
        recovered = observed["result"]["state"] == "SUCCEEDED" and {
            x["asset_id"] for x in items if x["state"] == "SUCCEEDED"
        } == set(aids[48:96])
    return {
        "scenarios": [queue_check, load_check, mid_check],
        "recovery": observed,
        "recovered_original_selection": recovered,
        "pass": recovered and all(r["pass"] for r in (queue_check, load_check, mid_check)),
    }


def main(model, manifest, output, rounds, cancel_only=False):
    output = output.resolve()
    output.mkdir(parents=True)
    manifest = manifest.resolve(strict=True)
    report = {
        "model": model,
        "status": "RUNNING",
        "rounds": [],
        "budget": BUDGET,
        "manifest_sha256": file_hash(manifest),
        "command": sys.argv,
        "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "script_sha256": file_hash(Path(__file__)),
    }
    try:
        declared = json.loads(manifest.read_text(encoding="utf-8"))["runtime_versions"]
        if any(version(name) != expected for name, expected in declared.items()):
            raise RuntimeError("model dependency version mismatch")
        report["versions"] = declared
        if model == "pixai":
            report["background_gpu_mib"] = gpu_mib()
            if report["background_gpu_mib"] > 2048:
                raise RuntimeError("background GPU exceeds approved start limit")
        source = output / "samples"
        expected = samples(source)
        report["sample_manifest_sha256"] = hashlib.sha256(
            json.dumps(expected, sort_keys=True).encode()
        ).hexdigest()
        atomic_report(output / "samples.json", expected)
        if cancel_only:
            directory = output / "cancel"
            directory.mkdir()
            report["cancellation"] = cancel_round(directory, manifest, expected, source, model)
            report["sample_identity_preserved"] = all(
                file_hash(source / name) == spec["sha256"] for name, spec in expected.items()
            )
            report["status"] = (
                "CANCEL_PASS"
                if report["cancellation"]["pass"] and report["sample_identity_preserved"]
                else "CANCEL_NOT_ACCEPTED"
            )
            return
        for number in range(rounds):
            print(f"{model} round {number + 1}", flush=True)
            directory = output / f"round-{number + 1}"
            directory.mkdir()
            row = busy_round(directory, manifest, expected, source, model, idle=number == 0)
            report["rounds"].append(row)
            atomic_report(output / "report.json", report)
        report["busy"] = summarize_requests(
            [window for r in report["rounds"] for window in r["busy"]], BUDGET["min_calls"]
        )
        report["idle"] = summarize_requests([report["rounds"][0]["idle"]], BUDGET["min_calls"])
        report["sample_identity_preserved"] = all(
            file_hash(source / name) == spec["sha256"] for name, spec in expected.items()
        )
        report["status"] = (
            "BUSY_PASS"
            if rounds >= 3
            and report["busy"]["pass"]
            and report["idle"]["pass"]
            and report["sample_identity_preserved"]
            and all(r["resource"]["pass"] for r in report["rounds"])
            else "BUSY_NOT_ACCEPTED"
        )
    except BaseException as exc:
        report.update(
            status="ERROR",
            error_type=type(exc).__name__,
            error_code=getattr(exc, "code", None),
            error=str(exc),
        )
        raise
    finally:
        atomic_report(output / "report.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=("wd", "pixai"), required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--rounds", type=int, choices=range(1, 11), default=3)
    parser.add_argument("--cancel-only", action="store_true")
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        main(args.model, args.manifest, args.output_dir, args.rounds, args.cancel_only)
