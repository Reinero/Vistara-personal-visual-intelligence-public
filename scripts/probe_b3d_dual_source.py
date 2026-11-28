"""Run the fixed-device dual-source preflight or P1 matrix through production APIs."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from importlib.metadata import version
from pathlib import Path
from threading import Event

import psutil

from pvi_core.vision.tagging import file_hash
from scripts.b3d_service_sampler import gpu_mib, nvidia_reading
from scripts.benchmark_b3d_service import (
    BUDGET,
    json_lines,
    observe_job,
    phases,
    predict,
    profile_for,
    read_load,
    request_metrics,
    resource_metrics,
    resources,
    results,
    sample_coverage,
    service,
    summarize_requests,
    wait_for,
)
from scripts.tagger_probe_support import atomic_report
from services.agent.client import OPERATIONS


def write(client, directory, operation, body, path=None):
    key = "b3d-preflight-" + operation
    with (directory / "intents.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps({"operation": operation, "key": key, "path": path, "body": body}), file=stream)
    return client.call(operation, body=body, operation_key=key, path=path)


def verify_queries(client, assets, members):
    evidence = []
    for member in members:
        matched = None
        for aid in assets[:6]:
            tagged = client.call(
                "asset_tags", path={"asset_id": aid}, query={"profile_id": member["profile_id"], "limit": 200}
            )
            for tag in sorted(tagged["predicted"], key=lambda item: item["score"], reverse=True)[:8]:
                query = "raw_tag:" + json.dumps(tag["name"], ensure_ascii=False)
                body = {
                    "filters": {},
                    "query_schema_version": 3,
                    "filter_query": query,
                    "label_scope": "EFFECTIVE",
                    "prediction_scope": {
                        "selection": "FIXED_SOURCES",
                        "source_ids": [member["source_id"]],
                        "support": "ANY",
                    },
                    "limit": min(200, len(assets)),
                }
                ids, cursors = set(), set()
                resolved = True
                while True:
                    found = client.call("search", body=body)
                    ids.update(item["asset_id"] for item in found["items"])
                    resolved &= found.get("resolved_source_ids") == [member["source_id"]]
                    cursor = found["next_cursor"]
                    if not cursor:
                        break
                    if cursor in cursors:
                        raise RuntimeError("repeated search cursor")
                    cursors.add(cursor)
                    body["cursor"] = cursor
                if aid in ids and ids <= set(assets) and resolved:
                    matched = {"source_id": member["source_id"], "query": query, "matched": sorted(ids)}
                    break
            if matched:
                break
        if not matched:
            raise RuntimeError("no fixed-source positive query was verified")
        evidence.append(matched)
    return evidence


def verify_receipts(directory, source_set_id, publication_job_id):
    db = directory / "data/db/pvi.sqlite3"
    receipts = []
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
        for intent in (
            json.loads(line)
            for line in (directory / "intents.jsonl").read_text(encoding="utf-8").splitlines()
        ):
            op = intent["operation"]
            path = OPERATIONS[op].path.format(**(intent["path"] or {}))
            row = connection.execute(
                "SELECT result_json FROM operation_receipts WHERE method='POST' AND path=? AND key=?",
                (path, intent["key"]),
            ).fetchone()
            expected = (
                ("source_set_id", source_set_id)
                if op == "create_source_set"
                else ("job_id", publication_job_id)
            )
            if not row or json.loads(row[0]).get(expected[0]) != expected[1]:
                raise RuntimeError(f"publication receipt mismatch: {op}")
            receipts.append({"key": intent["key"], "path": path, expected[0]: expected[1]})
    if len(receipts) != 2:
        raise RuntimeError("expected exactly two publication receipts")
    return receipts


def verify_pairs(directory, publication_job_id, profiles, assets):
    path = directory / "data/db/pvi.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        [snapshot] = connection.execute(
            "SELECT input_json FROM tag_source_builds WHERE job_id=?", (publication_job_id,)
        ).fetchone()
        assigned = Counter(
            (profile["profile_id"], asset, prediction, digest)
            for profile in profiles
            for asset, prediction, digest in connection.execute(
                """SELECT a.asset_id,a.prediction_id,p.checksum FROM tag_prediction_assignments a
                JOIN tag_prediction_artifacts p USING(prediction_id)
                WHERE a.profile_id=? AND a.state='READY'""",
                (profile["profile_id"],),
            )
        )
    frozen = Counter(
        (source["profile"]["profile_id"], row["asset_id"], row["prediction_id"], row["checksum"])
        for source in json.loads(snapshot)["sources"]
        for row in source["outputs"]
    )
    if assigned != frozen or frozen.total() != 2 * len(assets) or {row[1] for row in frozen} != set(assets):
        raise RuntimeError("publication references differ from ready model/asset assignments")
    return sorted(frozen.elements())


def run(
    wd, pixai, fixture, output, full_matrix=False, idle=False, auto_slice=False, wd_runtime=(), managed=False
):
    output.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "runs": [], "policy": "AUTO" if auto_slice else "FIXED"}
    try:
        manifests = [json.loads(path.read_text(encoding="utf-8")) for path in (wd, pixai)]
        for manifest in manifests:
            if any(version(name) != required for name, required in manifest["runtime_versions"].items()):
                raise ValueError("declared model dependency mismatch")
        report["manifest_sha256"] = [file_hash(path) for path in (wd, pixai)]
        full = json.loads((fixture / "samples.json").read_text(encoding="utf-8"))
        digest = hashlib.sha256(json.dumps(full, sort_keys=True).encode()).hexdigest()
        if digest != "87312fee5aa3554769a76a65238487ecbca6b16fe3cb9b8be15e743bf4cda628":
            raise ValueError("P0 sample manifest changed")
        expected = (
            dict(sorted(full.items()))
            if full_matrix
            else dict(sorted(full.items())[index * 16 + offset] for index in range(8) for offset in range(3))
        )
        pairs = len(expected) * 2
        report["samples"] = expected
        source = output / "samples"
        source.mkdir()
        for name, entry in expected.items():
            shutil.copyfile(fixture / "samples" / name, source / name)
            if file_hash(source / name) != entry["sha256"]:
                raise ValueError("frozen sample bytes changed")
        if full_matrix and not managed:
            report["background_gpu_mib"] = gpu_mib()
            if report["background_gpu_mib"] > 2048:
                raise RuntimeError("GPU background exceeds the P1 start budget")
        if wd_runtime:
            runner = run_managed if managed else run_isolated
            runner(wd, pixai, manifests[1], expected, source, output, report, wd_runtime)
            return report
        pool = None
        stop = Event()
        consumers = []
        windows = []
        idle_window = None
        try:
            with service(
                output,
                wd,
                expected,
                source,
                "pixai",
                additional_manifest=pixai,
                device_policy=report["policy"],
                wd_allow_mixed_cuda=auto_slice,
                sampler_above_normal=full_matrix,
            ) as active:
                settings, client, assets, import_job, wd_profile, health, trace = active
                if full_matrix:
                    pool = ThreadPoolExecutor(2)
                    pointer = [import_job]
                    epoch = time.monotonic() + 0.5
                    consumers = [
                        pool.submit(read_load, settings, output, pointer, assets, stop, epoch, index)
                        for index in range(2)
                    ]
                    if idle:
                        time.sleep(10.5)
                        start = time.monotonic()
                        wait_for(time.monotonic, lambda now: now >= start + 90, timeout=92, health=health)
                        idle_window = (start, start + 90)
                report.update(
                    run_dual(
                        client,
                        output,
                        assets,
                        wd_profile,
                        health,
                        trace,
                        manifests[1],
                        pairs,
                        report,
                        windows,
                        pointer if full_matrix else None,
                    )
                )
                if auto_slice:
                    report["recipe_refs"] = auto_references(output, report, assets)
                stop.set()
                for consumer in consumers:
                    consumer.result()
        finally:
            stop.set()
            if pool:
                pool.shutdown()
        if any(file_hash(source / name) != row["sha256"] for name, row in expected.items()):
            raise RuntimeError("source changed during probe")
        report["receipts"] = verify_receipts(
            output, report["readiness"]["active_source_set_id"], report["publication_job"]["id"]
        )
        report["verified_pairs"] = pairs
        if full_matrix:
            rows = [row for index in range(2) for row in json_lines(output / f"requests-{index}.jsonl")]
            report["busy"] = [request_metrics(rows, *window) for window in windows]
            report["idle"] = request_metrics(rows, *idle_window) if idle_window else None
            report["prepare_reads"] = request_metrics(rows, *report["prepare_window"])
            report["resources"] = resources(output, "pixai")
        report["status"] = "COLLECTED" if full_matrix else "PASS_FIXED_DEVICE_PREFLIGHT"
        if auto_slice:
            report["status"] = (
                "PASS_AUTO_SLICE" if report["resources"]["pass"] else "AUTO_RESOURCE_GATE_FAILED"
            )
        return report
    except BaseException as exc:
        report.update(status="ERROR", error=str(exc), error_type=type(exc).__name__)
        raise
    finally:
        atomic_report(output / "dual-report.json", report)


@contextmanager
def wd_environment(runtime):
    ort, *dll_dirs = runtime
    previous = {key: os.environ.get(key) for key in ("PYTHONPATH", "PATH")}
    try:
        for key, entries in (("PYTHONPATH", [ort]), ("PATH", dll_dirs)):
            os.environ[key] = os.pathsep.join(
                [*map(str, entries), *([previous[key]] if previous[key] else [])]
            )
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def worker_evidence(directory, client):
    pid = int((directory / "worker-observer.pid").read_text(encoding="utf-8"))
    process = psutil.Process(pid)
    dlls = sorted(
        m.path
        for m in process.memory_maps(grouped=True)
        if m.path.lower().endswith(".dll")
        and Path(m.path).name.lower().startswith(("cudnn", "cublas", "cudart", "onnxruntime", "torch_cuda"))
    )
    return {
        "pid": pid,
        "created": process.create_time(),
        "epoch": client.call("runtime")["epoch"],
        "dlls": dlls,
    }


def verify_worker_libraries(worker, wd_runtime=None):
    by_name = {}
    for item in worker["dlls"]:
        path = Path(item).resolve()
        by_name.setdefault(path.name.lower(), set()).add(path.parent)
    if wd_runtime is not None:
        ort, cuda, cudnn = wd_runtime
        expected = {
            "onnxruntime_providers_cuda.dll": ort / "onnxruntime/capi",
            "cublas64_13.dll": cuda,
            "cudnn64_9.dll": cudnn,
        }
    else:
        from importlib.util import find_spec

        spec = find_spec("torch")
        if spec is None or spec.origin is None:
            raise RuntimeError("Torch package path unavailable")
        lib = Path(spec.origin).resolve().parent / "lib"
        expected = {name: lib for name in ("torch_cuda.dll", "cublas64_12.dll", "cudnn64_9.dll")}
        if "cublas64_13.dll" in by_name or "onnxruntime_providers_cuda.dll" in by_name:
            raise RuntimeError("PixAI worker unexpectedly mapped the WD GPU runtime")
    for name, parent in expected.items():
        if by_name.get(name) != {parent.resolve()}:
            raise RuntimeError(f"unexpected mapped path for {name}: {by_name.get(name)}")
    cudnn = expected["cudnn64_9.dll"].resolve()
    if any(paths != {cudnn} for name, paths in by_name.items() if name.startswith("cudnn")):
        raise RuntimeError("process mapped cuDNN components from multiple suites")


def verify_retired(worker):
    def retired():
        try:
            return psutil.Process(worker["pid"]).create_time() != worker["created"]
        except psutil.NoSuchProcess:
            return True

    wait_for(retired, bool, timeout=8)


def install_managed_trace(path):
    """Record exact launch-to-reap envelopes in the acceptance worker only."""
    from pvi_core.vision.model_process import ModelProcesses

    original_run, original_start = ModelProcesses.run, ModelProcesses.start

    def start(self, request, *args, **kwargs):
        process, owner, body = original_start(self, request, *args, **kwargs)
        if request["action"] == "predict":
            try:
                self._probe_child = [process.pid, psutil.Process(process.pid).create_time()]
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                self._probe_child = None  # Keep the launcher's normal process cleanup.
        return process, owner, body

    def timed(self, manifest, job, stopping, **kwargs):
        start_time = time.monotonic()
        self._probe_child = None
        try:
            return original_run(self, manifest, job, stopping, **kwargs)
        finally:
            with Path(path).open("a", encoding="utf-8") as out:
                print(
                    json.dumps(
                        {
                            "start": start_time,
                            "end": time.monotonic(),
                            "worker_pid": os.getpid(),
                            "job_id": job["job_id"],
                            "child": self._probe_child,
                        }
                    ),
                    file=out,
                )

    ModelProcesses.start, ModelProcesses.run = start, timed


def managed_predict(client, directory, profile, assets, name):
    preview = client.call(
        "preview_prediction", body={"profile_id": profile["profile_id"], "asset_ids": assets}
    )
    body = {
        "profile_id": profile["profile_id"],
        "selection_id": preview["selection_id"],
        "expected_catalog_revision": preview["catalog_revision"],
    }
    key = f"b3d-managed-predict-{name}"
    with (directory / "prediction-intents.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps({"key": key, "body": body}), file=stream)
    return client.call("predict", body=body, operation_key=key)


def window_samples(rows, start, end):
    timestamps = [row["time"] for row in rows]
    left, right = bisect_left(timestamps, start), bisect_right(timestamps, end)
    bracket = rows[max(0, left - 1) : min(len(rows), right + 1)]
    covered = bool(bracket) and bracket[0]["time"] <= start < end <= bracket[-1]["time"]
    gap = max((b["time"] - a["time"] for a, b in zip(bracket, bracket[1:])), default=0)
    return rows[left:right], covered, gap


def managed_stage_metrics(rss, gpu, lifetime, model):
    start, end = lifetime["start"], lifetime["end"]
    rows, rss_covered, rss_gap = window_samples(rss, start, end)
    vram, gpu_covered, gpu_gap = window_samples(gpu, start, end)
    result = resource_metrics(rows, vram, model)
    child = tuple(lifetime["child"])
    child_rows = [i for i, row in enumerate(rows) if child in {tuple(p[:2]) for p in row["processes"]}]
    child_covered = (
        len(child_rows) >= 2
        and child_rows == list(range(child_rows[0], child_rows[-1] + 1))
        and rows[child_rows[0]]["time"] - start <= BUDGET["rss_gap"]
        and end - rows[child_rows[-1]]["time"] <= BUDGET["rss_gap"]
    )
    result.update(
        coverage_pass=rss_covered and gpu_covered and child_covered,
        child_rss_samples=len(child_rows),
        rss_gap=rss_gap,
        gpu_gap=gpu_gap,
        lifetime=lifetime,
    )
    result["pass"] &= (
        result["coverage_pass"] and rss_gap <= BUDGET["rss_gap"] and gpu_gap <= BUDGET["gpu_gap"]
    )
    return result


def managed_resources(directory, report):
    events = json_lines(directory / "managed-lifetimes.jsonl")
    if len(events) != 2 or any(event["worker_pid"] != report["worker_pid"] for event in events):
        raise RuntimeError("two model lifetimes must come from the same owned queue worker")
    observed = {(item["pid"], item["created"]) for item in report["workers"]}
    mapped = {
        "wd"
        if any(Path(d).name.lower() == "onnxruntime_providers_cuda.dll" for d in item["dlls"])
        else "pixai": (item["pid"], item["created"])
        for item in report["workers"]
    }
    if (
        set(mapped) != {"wd", "pixai"}
        or {tuple(e["child"] or ()) for e in events} != observed
        or events[0]["end"] > events[1]["start"]
    ):
        raise RuntimeError("invalid or overlapping model-process lifetimes")
    rss, gpu = [json_lines(directory / f"{name}.jsonl") for name in ("rss", "gpu")]
    if any(len(observed & {tuple(p[:2]) for p in row["processes"]}) > 1 for row in rss):
        raise RuntimeError("RSS sampler observed both model processes at once")
    stages = {}
    for e, model, run in zip(events, ("wd", "pixai"), report["runs"], strict=True):
        if e["job_id"] != run["id"] or tuple(e["child"]) != mapped[model]:
            raise RuntimeError("job, observed DLLs and sampled process do not identify the same model")
        stages[model] = managed_stage_metrics(rss, gpu, e, model)
    return stages


def managed_start_gate(report, key, seconds, health=lambda: None, *, exclusive=False):
    readings = report[f"{key}_checks"] = []
    deadline = time.monotonic() + seconds
    while True:
        health()
        identity, report[key] = nvidia_reading()
        if report.setdefault("nvidia_device", identity) != identity:
            raise RuntimeError("NVIDIA device changed during preflight")
        readings.append([time.monotonic(), report[key]])
        if report[key] < report["start_limit_mib"] or (
            report[key] == report["start_limit_mib"] and not exclusive
        ):
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f"GPU background exceeds managed start budget: {identity['name']} "
                               f"({identity['uuid']}, PCI {identity['pci_bus_id']}), {report[key]} MiB: {key}")
        time.sleep(2)


def run_managed(wd, pixai_path, pixai, expected, source, output, report, wd_runtime):
    formal = len(expected) == 128
    report["start_limit_mib"] = 2048 if formal else 4096
    managed_start_gate(report, "background_gpu_mib", 180 if formal else 0)
    config = {
        "enabled": True,
        **dict(zip(("wd_ort_root", "wd_cuda_bin", "wd_cudnn_bin"), map(str, wd_runtime), strict=True)),
    }
    report.update(isolation="managed_single_service", workers=[], read_errors=[])
    windows = []
    with (
        service(
            output,
            wd,
            expected,
            source,
            "pixai",
            additional_manifest=pixai_path,
            device_policy="AUTO",
            wd_allow_mixed_cuda=True,
            model_processes=config,
            sampler_above_normal=not formal,
            sampler_high_priority=formal,
            managed_trace=True,
        ) as active,
        ExitStack() as readers,
    ):
        settings, client, assets, import_job, wd_profile, health, _ = active
        profiles, members = dual_profiles(client, wd_profile, pixai)
        report["members"] = members
        epoch = client.call("runtime")["epoch"]
        parent = psutil.Process(int((output / "worker-observer.pid").read_text(encoding="utf-8")))
        report["worker_pid"] = parent.pid
        pointer = [import_job]
        if formal:
            stop = Event()
            pool = readers.enter_context(ThreadPoolExecutor(2))
            readers.callback(stop.set)
            slots = time.monotonic() + 0.5
            consumers = [
                pool.submit(read_load, settings, output, pointer, assets, stop, slots, i) for i in range(2)
            ]
            idle_start = slots + 10
            wait_for(time.monotonic, lambda now: now >= idle_start + 90, timeout=102, health=health)
            managed_start_gate(report, "pre_submit_gpu_mib", 180, health)
        wd_job, pixai_job = [
            managed_predict(client, output, profile, assets, name)
            for profile, name in zip(profiles, ("wd", "pixai"), strict=True)
        ]
        report["queue_observation"] = []
        for entry in (wd_job, pixai_job, wd_job):
            state = client.call("job", path={"job_id": entry["job_id"]})["state"]
            report["queue_observation"].append(
                {"time": time.monotonic(), "job_id": entry["job_id"], "state": state}
            )
        if [row["state"] for row in report["queue_observation"]] != ["RUNNING", "QUEUED", "RUNNING"]:
            raise RuntimeError("second managed prediction was not observed queued inside the first run")
        seen = {}
        last = 0.0

        def observe():
            nonlocal last
            health()
            now = time.monotonic()
            if now - last < 0.5:
                return
            last = now
            children = parent.children()
            if len(children) > 1:
                raise RuntimeError("more than one model process owned by the queue worker")
            for child in children:
                try:
                    identity = child.pid, child.create_time()
                    dlls = [
                        m.path
                        for m in child.memory_maps(grouped=True)
                        if m.path.lower().endswith(".dll")
                        and Path(m.path)
                        .name.lower()
                        .startswith(("cudnn", "cublas", "cudart", "onnxruntime", "torch_cuda"))
                    ]
                    if dlls:
                        # A teardown sample may be missing libraries that were
                        # loaded earlier by the same process. Preserve all observations.
                        dlls = sorted(set(dlls) | set(seen.get(identity, {}).get("dlls", [])))
                        seen[identity] = {
                            "pid": child.pid,
                            "created": identity[1],
                            "epoch": epoch,
                            "dlls": dlls,
                        }
                except psutil.NoSuchProcess:
                    pass

        for submitted in (wd_job, pixai_job):
            pointer[0] = submitted["job_id"]
            observed = observe_job(client, submitted["job_id"], observe, read_errors=report["read_errors"])
            actual = {
                r["asset_id"] for r in results(client, submitted["job_id"]) if r["state"] == "SUCCEEDED"
            }
            report["runs"].append(observed | {"run_id": submitted["run_id"], "assets": sorted(actual)})
            add_window(windows, observed)
            if actual != set(assets) or observed["result"]["state"] != "SUCCEEDED":
                raise RuntimeError("managed prediction did not cover the exact frozen assets")
        report["workers"] = list(seen.values())
        if len(seen) != 2:
            raise RuntimeError(f"expected two observed model processes, saw {len(seen)}")
        for worker in seen.values():
            wd_worker = any(Path(d).name.lower() == "onnxruntime_providers_cuda.dll" for d in worker["dlls"])
            verify_worker_libraries(worker, wd_runtime if wd_worker else None)
            verify_retired(worker)
        if client.call("runtime")["epoch"] != epoch:
            raise RuntimeError("runtime epoch changed during managed predictions")
        report.update(
            publish_dual(
                client, output, assets, profiles, members, health, 2 * len(expected), report, windows, pointer
            )
        )
        if client.call("runtime")["epoch"] != epoch:
            raise RuntimeError("runtime epoch changed during managed publication")
        report["recipe_refs"] = auto_references(output, report, assets)
        if formal:
            stop.set()
            for consumer in consumers:
                consumer.result()
            raw_reads = [row for i in range(2) for row in json_lines(output / f"requests-{i}.jsonl")]
            report["busy"] = summarize_requests(
                [request_metrics(raw_reads, *w) for w in windows], BUDGET["min_calls"]
            )
            report["idle"] = summarize_requests(
                [request_metrics(raw_reads, idle_start, idle_start + 90)], BUDGET["min_calls"]
            )
            report["prepare_reads"] = request_metrics(raw_reads, *report["prepare_window"])
    report["receipts"] = verify_receipts(
        output, report["readiness"]["active_source_set_id"], report["publication_job"]["id"]
    )
    report["verified_pairs"] = 2 * len(expected)
    report["resources"] = resources(output, "pixai")
    report["stage_resources"] = managed_resources(output, report)
    passed = report["resources"]["pass"] and all(
        stage["pass"] for stage in report["stage_resources"].values()
    )
    if formal:
        passed &= report["busy"]["pass"] and report["idle"]["pass"] and not report["read_errors"]
    report["status"] = "PASS_AUTO_MANAGED" if passed else "AUTO_MANAGED_GATE_FAILED"


def isolated_resources(directory, worker, model):
    report = resources(directory, model, sample_gpu=True)
    trace = phases(directory / "worker-phases.txt")
    start, end = trace[0][0], trace[-1][0]
    report["coverage_pass"] = sample_coverage(directory, worker["pid"], start, end)
    report["pass"] &= report["coverage_pass"]
    return report


def run_isolated(wd, pixai_path, pixai, expected, source, output, report, wd_runtime):
    first, second = (output / name for name in ("wd-process", "pixai-process"))
    first.mkdir()
    second.mkdir()
    pairs, windows = 2 * len(expected), []
    report.update(isolation="sequential_service_restart_same_database", workers=[], read_errors=[])
    with (
        wd_environment(wd_runtime),
        service(
            first,
            wd,
            expected,
            source,
            "pixai",
            additional_manifest=pixai_path,
            device_policy="AUTO",
            wd_allow_mixed_cuda=True,
            sampler_above_normal=True,
        ) as active,
    ):
        settings, client, assets, import_job, wd_profile, health, trace = active
        profiles, members = dual_profiles(client, wd_profile, pixai)
        report["members"] = members
        predict_stage(client, profiles[0], assets, health, report, windows)
        verify_calls(trace, len(expected))
        report["workers"].append(worker_evidence(first, client))
        verify_worker_libraries(report["workers"][-1], wd_runtime)
        wait_for(
            lambda: json_lines(first / "gpu.jsonl")[-1]["time"],
            lambda stamp: stamp >= phases(trace)[-1][0],
            timeout=3,
            health=health,
        )
    verify_retired(report["workers"][0])
    report["resources_wd"] = isolated_resources(first, report["workers"][0], "wd")
    if gpu_mib() > 2048:
        raise RuntimeError("GPU background exceeds start budget after stopping WD")
    with service(
        second,
        wd,
        expected,
        source,
        "pixai",
        device_policy="AUTO",
        resume=(settings.data_dir, assets, import_job, wd_profile),
        sampler_above_normal=True,
    ) as active:
        _, client, _, _, _, health, trace = active
        predict_stage(client, profiles[1], assets, health, report, windows)
        verify_calls(trace, len(expected))
        report["workers"].append(worker_evidence(second, client))
        old, new = report["workers"]
        verify_worker_libraries(new)
        if old["epoch"] == new["epoch"] or (old["pid"], old["created"]) == (new["pid"], new["created"]):
            raise RuntimeError("WD and PixAI did not use fresh process identities")
        report.update(publish_dual(client, first, assets, profiles, members, health, pairs, report, windows))
        report["recipe_refs"] = auto_references(first, report, assets)
    verify_retired(report["workers"][1])
    report["resources_pixai"] = isolated_resources(second, report["workers"][1], "pixai")
    if any(file_hash(source / name) != row["sha256"] for name, row in expected.items()):
        raise RuntimeError("source changed during isolated probe")
    report["receipts"] = verify_receipts(
        first, report["readiness"]["active_source_set_id"], report["publication_job"]["id"]
    )
    report["verified_pairs"] = pairs
    report["status"] = (
        "PASS_AUTO_SLICE"
        if report["resources_wd"]["pass"] and report["resources_pixai"]["pass"]
        else "AUTO_RESOURCE_GATE_FAILED"
    )


def run_dual(client, output, assets, wd_profile, health, trace, pixai, pairs, report, windows, pointer):
    profiles, members = dual_profiles(client, wd_profile, pixai)
    report["members"] = members
    for profile in profiles:
        predict_stage(client, profile, assets, health, report, windows, pointer)
    verify_calls(trace, pairs)
    return publish_dual(client, output, assets, profiles, members, health, pairs, report, windows, pointer)


def dual_profiles(client, wd_profile, pixai):
    models = client.call("predictors")["items"]
    pixai_fp = next(model["fingerprint"] for model in models if model["tagger_id"] == pixai["tagger_id"])
    profiles = [wd_profile, profile_for(client, pixai_fp, pixai, "b3d-pixai-v1")]
    members = [
        {"source_id": profile["model_source_id"], "profile_id": profile["profile_id"]} for profile in profiles
    ]
    if len({member["source_id"] for member in members}) != 2:
        raise RuntimeError("expected two distinct sources")
    return profiles, members


def predict_stage(client, profile, assets, health, report, windows, pointer=None):
    submitted = predict(client, profile, assets)
    if pointer is not None:
        pointer[0] = submitted["job_id"]
    observed = observe_job(client, submitted["job_id"], health, read_errors=report.get("read_errors"))
    add_window(windows, observed)
    read_start = time.monotonic()
    actual = {
        item["asset_id"] for item in results(client, submitted["job_id"]) if item["state"] == "SUCCEEDED"
    }
    report["runs"].append(
        {
            **observed,
            "run_id": submitted["run_id"],
            "job_id": submitted["job_id"],
            "assets": sorted(actual),
            "results_read_seconds": time.monotonic() - read_start,
        }
    )
    if observed["result"]["state"] != "SUCCEEDED" or actual != set(assets):
        raise RuntimeError("prediction did not cover the exact frozen assets")
    report["runs"][-1]["state"] = "SUCCEEDED"
    print(f"Prediction {submitted['job_id']}: {len(actual)} assets", flush=True)


def verify_calls(trace, pairs):
    if trace.read_text(encoding="utf-8").count("inference_end") != pairs:
        raise RuntimeError(f"expected {pairs} actual adapter calls")


def publish_dual(
    client, output, assets, profiles, members, health, pairs, report, windows, pointer=None, *, timeout=150
):
    start = time.monotonic()
    selection = write(
        client,
        output,
        "create_source_set",
        {"format_version": 1, "aggregation_version": 1, "conflict_groups": [], "members": members},
    )
    created = time.monotonic()
    path = {"source_set_id": selection["source_set_id"]}
    preview = client.call("preview_source_set", path=path, body={"asset_ids": assets})
    previewed = time.monotonic()
    report["preview"] = preview
    if any(preview["coverage"][key] != pairs for key in ("total_pairs", "ready_pairs")):
        raise RuntimeError("expected full dual-source coverage")
    accepted = write(
        client,
        output,
        "activate_source_set",
        {
            "selection_id": preview["selection_id"],
            "expected_activation_revision": preview["activation_revision"],
            "expected_projection_id": preview["expected_projection_id"],
            "confirm_partial": False,
        },
        path,
    )
    accepted_at = time.monotonic()
    if pointer is not None:
        pointer[0] = accepted["job_id"]
    published = observe_job(
        client, accepted["job_id"], health, read_errors=report.get("read_errors"), timeout=timeout
    )
    add_window(windows, published)
    ready = client.call("projection_readiness")
    report.update(
        publication_job=published,
        readiness=ready,
        prepare_window=(start, accepted_at),
        timings={
            "create_seconds": created - start,
            "preview_seconds": previewed - created,
            "accept_seconds": accepted_at - previewed,
            "accept_to_current_seconds": time.monotonic() - accepted_at,
        },
    )
    if (
        published["result"]["state"] != "SUCCEEDED"
        or not ready["current"]
        or ready["active_source_set_id"] != path["source_set_id"]
    ):
        raise RuntimeError("dual-source projection not current")
    return {
        "references": verify_pairs(output, accepted["job_id"], profiles, assets),
        "fixed_source_queries": verify_queries(client, assets, members),
    }


def add_window(windows, observation):
    if observation["running_observed"] is not None:
        windows.append((observation["running_observed"], observation["terminal_observed"]))


def auto_references(directory, report, assets):
    from scripts.probe_pixai_g3 import read_refs

    evidence = {}
    for member, run, placement in zip(report["members"], report["runs"], ("MIXED", "GPU_ONLY"), strict=True):
        execution = run["result"]["device_execution"]
        current = execution["current"]
        if (
            execution["policy"] != "AUTO"
            or current["device"] != "cuda:0"
            or current["placement"] != placement
        ):
            raise RuntimeError(f"AUTO did not use the expected {placement} recipe: {execution}")
        refs = read_refs(directory, run["run_id"])
        published = {tuple(row[1:]) for row in report["references"] if row[0] == member["profile_id"]}
        if (
            {tuple(row[:3]) for row in refs} != published
            or {row[0] for row in refs} != set(assets)
            or any(row[3] != "cuda:0" for row in refs)
        ):
            raise RuntimeError("AUTO publication did not bind actual completed device references")
        evidence[placement] = {"current": current, "refs": refs}
    return evidence


def matrix(wd, pixai, fixture, output, rounds):
    output.mkdir(parents=True, exist_ok=False)
    reports = []
    for index in range(rounds):
        directory = output / f"round-{index + 1}"
        try:
            reports.append(run(wd, pixai, fixture, directory, full_matrix=True, idle=index == 0))
        except Exception as exc:
            print(f"{directory.name}: {exc}", flush=True)
            reports.append(json.loads((directory / "dual-report.json").read_text(encoding="utf-8")))
    busy = summarize_requests(
        [window for report in reports for window in report.get("busy", [])], BUDGET["min_calls"]
    )
    idle = summarize_requests(
        [report["idle"] for report in reports if report.get("idle")], BUDGET["min_calls"]
    )
    passed = (
        rounds >= 3
        and busy["pass"]
        and idle["pass"]
        and all(report["status"] == "COLLECTED" and report["resources"]["pass"] for report in reports)
    )
    atomic_report(
        output / "matrix.json",
        {
            "status": "PASS" if passed else "NOT_PASSED",
            "busy": busy,
            "idle": idle,
            "rounds": [
                {key: report.get(key) for key in ("status", "verified_pairs", "resources", "error")}
                for report in reports
            ],
        },
    )
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("wd", "pixai", "fixture", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rounds", type=int, choices=range(1, 11))
    mode.add_argument("--fixed-round", action="store_true")
    mode.add_argument("--auto-slice", action="store_true")
    mode.add_argument("--auto-isolated", nargs=3, type=Path, metavar=("ORT_GPU", "CUDA_BIN", "CUDNN_BIN"))
    mode.add_argument("--auto-managed", nargs=3, type=Path, metavar=("ORT_GPU", "CUDA_BIN", "CUDNN_BIN"))
    mode.add_argument("--auto-managed-full", nargs=3, type=Path, metavar=("ORT_GPU", "CUDA_BIN", "CUDNN_BIN"))
    args = parser.parse_args()
    paths = (args.wd.resolve(), args.pixai.resolve(), args.fixture.resolve(), args.output.resolve())
    if args.rounds:
        raise SystemExit(0 if matrix(*paths, args.rounds) else 1)
    if args.fixed_round:
        report = run(*paths, full_matrix=True)
        raise SystemExit(0 if report["resources"]["pass"] else 1)
    if args.auto_slice:
        report = run(*paths, full_matrix=True, auto_slice=True)
        raise SystemExit(0 if report["status"] == "PASS_AUTO_SLICE" else 1)
    if args.auto_isolated:
        if os.name != "nt" or not all(path.is_dir() for path in args.auto_isolated):
            parser.error("--auto-isolated requires Windows and three runtime directories")
        report = run(
            *paths,
            full_matrix=True,
            auto_slice=True,
            wd_runtime=tuple(path.resolve(strict=True) for path in args.auto_isolated),
        )
        raise SystemExit(0 if report["status"] == "PASS_AUTO_SLICE" else 1)
    if args.auto_managed or args.auto_managed_full:
        report = run(
            *paths,
            full_matrix=bool(args.auto_managed_full),
            auto_slice=True,
            wd_runtime=tuple(p.resolve(strict=True) for p in (args.auto_managed or args.auto_managed_full)),
            managed=True,
        )
        raise SystemExit(0 if report["status"] == "PASS_AUTO_MANAGED" else 1)
    run(*paths)
