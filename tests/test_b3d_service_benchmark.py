import json
import sys
import time
from pathlib import Path
from subprocess import Popen
from threading import Event
from types import SimpleNamespace

import pytest

from pvi_core.kernel.types import PVIError
from scripts.benchmark_b3d_service import request_metrics, resources, summarize_requests


def test_incomplete_or_timed_out_load_cannot_pass():
    rows = [
        {"scheduled": 1, "start": 1, "end": 1.2, "outcome": "OK", "operation": "search"},
        {"scheduled": 2, "start": 2, "end": 7.1, "outcome": "TIME_BUDGET", "operation": "thumbnail"},
        {"scheduled": 3, "start": 7.1, "end": 7.1, "outcome": "MISSED", "operation": "job"},
    ]
    measured = request_metrics(rows, 1, 8)
    summary = summarize_requests([measured], 1)
    assert summary["errors"] == summary["missed"] == 1
    assert not summary["pass"]
    assert summary["endpoints"]["thumbnail"]["count"] == 0


def test_sampling_child_keeps_raw_records_and_returns_failure_on_stop_line(tmp_path):
    import os

    root = Path(__file__).resolve().parents[1]
    with Popen(
        [
            sys.executable,
            "-m",
            "scripts.b3d_service_sampler",
            str(tmp_path),
            str(os.getpid()),
            "wd",
            "--rss-timing",
        ],
        cwd=root,
    ) as child:
        try:
            target = tmp_path / "rss.jsonl"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not (target.exists() and target.stat().st_size):
                time.sleep(0.03)
            assert target.read_text(encoding="utf-8").strip()
            (tmp_path / "sampler.fault").write_text("RSS_STOP_LINE", encoding="utf-8")
            assert child.wait(timeout=5) == 2
            timing = json.loads((tmp_path / "rss-timing.jsonl").read_text(encoding="utf-8").splitlines()[0])
            assert timing["time"] == json.loads(target.read_text(encoding="utf-8").splitlines()[0])["time"]
            assert all(
                timing[name] >= 0
                for name in (
                    "enumerate_seconds",
                    "process_metrics_seconds",
                    "system_metrics_seconds",
                    "rss_write_seconds",
                )
            )
            assert not (tmp_path / "report.json").exists()
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)


def test_n1_gpu_cap_can_be_applied_without_changing_b3d_gate(tmp_path):
    rss = [[101, 1, 1024, 1024], [102, 1, 1024, 1024]]
    (tmp_path / "rss.jsonl").write_text(
        "\n".join(json.dumps({"time": stamp, "processes": rss}) for stamp in (0.0, 0.04))
    )
    gpu = tmp_path / "gpu.jsonl"
    gpu.write_text('{"time":0,"mib":6462}\n{"time":1,"mib":1750}\n')
    assert not resources(tmp_path, "pixai")["pass"]
    assert resources(tmp_path, "pixai", gpu_limit_mib=12 * 1024)["pass"]
    gpu.write_text('{"time":0,"mib":12289}\n{"time":1,"mib":1750}\n')
    assert not resources(tmp_path, "pixai", gpu_limit_mib=12 * 1024)["pass"]


def test_rss_writer_preserves_samples_while_flush_is_blocked(tmp_path, monkeypatch):
    from scripts.b3d_service_sampler import RssWriter

    output = tmp_path / "rss.jsonl"
    timing = tmp_path / "rss-timing.jsonl"
    entered, release = Event(), Event()
    original_open = Path.open

    class SlowFlush:
        def __enter__(self):
            self.stream = original_open(output, "x", encoding="utf-8")
            return self

        def __exit__(self, *args):
            self.stream.close()

        def write(self, text):
            self.stream.write(text)

        def flush(self):
            entered.set()
            assert release.wait(5)
            self.stream.flush()

    def instrument(path, mode="r", *args, **kwargs):
        return SlowFlush() if path == output and mode == "x" else original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", instrument)
    with RssWriter(output, timing, tmp_path / "sampler.fault") as writer:
        try:
            writer.put({"time": 1}, {"time": 1})
            assert entered.wait(5)
            writer.put({"time": 2}, {"time": 2})
        finally:
            release.set()
    traces = [json.loads(line) for line in timing.read_text().splitlines()]
    assert [row["time"] for row in traces] == [1, 2]
    assert [json.loads(line)["time"] for line in output.read_text().splitlines()] == [1, 2]
    assert all(
        row[key] >= 0
        for row in traces
        for key in ("rss_encode_seconds", "rss_write_seconds", "rss_flush_seconds")
    )


def test_rss_writer_failure_is_reported(tmp_path):
    from scripts.b3d_service_sampler import RssWriter

    output = tmp_path / "rss.jsonl"
    output.write_text("original")
    fault = tmp_path / "sampler.fault"
    with pytest.raises(RuntimeError, match="RSS writer failed"), RssWriter(output, None, fault):
        pass
    assert output.read_text() == "original"
    assert fault.read_text().startswith("RSS_WRITER_FAILED")


def test_wd_gpu_has_a_four_gib_rss_cap_and_still_checks_gpu(tmp_path):
    from scripts.probe_b3d_dual_source import isolated_resources

    rss = [[101, 1, 2**30, 2**30], [102, 1, 4 * 2**30, 4 * 2**30]]
    (tmp_path / "rss.jsonl").write_text(
        "\n".join(json.dumps({"time": stamp, "processes": rss}) for stamp in (0.0, 0.04))
    )
    gpu = tmp_path / "gpu.jsonl"
    gpu.write_text('{"time":0,"mib":1500}\n{"time":1,"mib":1750}\n')
    worker = {"pid": 102}
    (tmp_path / "worker-phases.txt").write_text("0.01 load_start\n0.03 close_end\n")
    (tmp_path / "cleanup.json").write_text('{"state":"STOPPED","sampler_exit":0}')
    wd = isolated_resources(tmp_path, worker, "wd")
    pixai = isolated_resources(tmp_path, worker, "pixai")
    assert wd["coverage_pass"] and wd["rss_limit_bytes"] == 4 * 2**30 and not wd["pass"]
    assert pixai["coverage_pass"] and pixai["rss_limit_bytes"] == 10 * 2**30 and pixai["pass"]
    rss[1][2] = 3 * 2**30
    (tmp_path / "rss.jsonl").write_text(
        "\n".join(json.dumps({"time": stamp, "processes": rss}) for stamp in (0.0, 0.04))
    )
    assert isolated_resources(tmp_path, worker, "wd")["pass"]
    gpu.write_text('{"time":0,"mib":1500}\n{"time":1,"mib":6145}\n')
    assert not isolated_resources(tmp_path, worker, "wd")["pass"]


def test_managed_stage_requires_child_coverage_and_does_not_charge_next_model():
    from scripts.probe_b3d_dual_source import managed_stage_metrics

    rss = [
        {"time": i / 10, "processes": [[1, 10, 2**30, 2**30, 0], [2, 20, 2**30, 2**30, 0]]} for i in range(21)
    ]
    rss[-1]["processes"].append([3, 30, 6 * 2**30, 6 * 2**30, 0])
    gpu = [{"time": i * 0.5, "mib": 2000} for i in range(5)]
    lifetime = {"child": [2, 20], "start": 0.05, "end": 1.95}
    assert managed_stage_metrics(rss, gpu, lifetime, "wd")["pass"]
    rss[10]["processes"][1][2] = 4 * 2**30
    assert not managed_stage_metrics(rss, gpu, lifetime, "wd")["pass"]
    assert managed_stage_metrics(rss, gpu, lifetime, "pixai")["pass"]
    rss[10]["processes"][1][2] = 2**30
    rss[10]["processes"][1][1] = 21  # Reused PID, not the same child.
    assert not managed_stage_metrics(rss, gpu, lifetime, "wd")["coverage_pass"]
    assert not managed_stage_metrics(rss, gpu[1:], lifetime, "pixai")["coverage_pass"]


def test_cancelled_job_without_matching_worker_phase_does_not_pass(tmp_path):
    from scripts.benchmark_b3d_service import cancel

    trace = tmp_path / "trace.txt"
    trace.write_text(f"{time.monotonic() - 1} load_start\n", encoding="utf-8")

    def call(operation, **kwargs):
        if operation == "job_items":
            return {"items": []}
        if operation == "cancel_job":
            return {"state": "RUNNING"}
        assert operation == "job"
        return {"state": "CANCELLED"}

    result = cancel(SimpleNamespace(call=call), "job", "inference", trace, lambda: None)
    assert not result["phase_observed"]
    assert not result["pass"]


def test_isolation_rejects_mixed_cudnn_component_paths(tmp_path):
    from scripts.probe_b3d_dual_source import verify_worker_libraries

    ort, cuda, cudnn = (tmp_path / name for name in ("ort", "cuda", "cudnn"))
    dlls = [
        ort / "onnxruntime/capi/onnxruntime_providers_cuda.dll",
        cuda / "cublas64_13.dll",
        cudnn / "cudnn64_9.dll",
        cudnn / "cudnn_graph64_9.dll",
    ]
    verify_worker_libraries({"dlls": list(map(str, dlls))}, (ort, cuda, cudnn))
    dlls[-1] = tmp_path / "torch/lib/cudnn_graph64_9.dll"
    with pytest.raises(RuntimeError, match="multiple suites"):
        verify_worker_libraries({"dlls": list(map(str, dlls))}, (ort, cuda, cudnn))


def test_isolated_observer_only_retries_bounded_reads():
    from scripts.benchmark_b3d_service import observe_job

    replies = iter(["AGENT_READ_FAILED", "SUCCEEDED"])

    def call(operation, **_):
        assert operation == "job"
        current = next(replies)
        if current != "SUCCEEDED":
            raise PVIError(current, "read failure", 503)
        return {"state": current}

    errors = []
    assert observe_job(SimpleNamespace(call=call), "job", lambda: None, read_errors=errors)["result"] == {
        "state": "SUCCEEDED"
    }
    assert [error["code"] for error in errors] == ["AGENT_READ_FAILED"]

    def unavailable(*_, **__):
        raise PVIError("AGENT_READ_FAILED", "read failure", 503)

    with pytest.raises(PVIError, match="read failure"):
        observe_job(SimpleNamespace(call=unavailable), "job", lambda: None, read_errors=errors)
    assert len(errors) == 3


def test_real_import_pages_collect_the_frozen_file_inventory():
    from scripts.benchmark_b3d_service import page_items, verify_import_inventory

    seen = []
    a = {"relative_path": "one/a.png", "sha256": "a", "size": 12}
    b = {"relative_path": "two/b.png", "sha256": "b", "size": 21}

    def call(operation, *, path, query):
        seen.append((operation, path, query))
        if "cursor" not in query:
            return {"items": [a], "next_cursor": "closed-scope:1"}
        return {"items": [b], "next_cursor": None}

    client = SimpleNamespace(call=call)
    rows = list(page_items(client, "preparation_items", path={"preparation_id": "p"}))
    assert seen[-1][2]["cursor"] == "closed-scope:1"
    expected = {"one/a.png": {"sha256": "a", "bytes": 12}, "two/b.png": {"sha256": "b", "bytes": 21}}
    verify_import_inventory(rows, expected)
    with pytest.raises(RuntimeError, match="differs"):
        verify_import_inventory([a, b | {"sha256": "changed"}], expected)
    with pytest.raises(RuntimeError, match="duplicate"):
        verify_import_inventory([*rows, b], expected)


@pytest.mark.parametrize(
    ("used", "exclusive", "allowed"), [(2047, True, True), (2048, True, False), (2048, False, True)]
)
def test_managed_start_gate_respects_exclusive_boundary(monkeypatch, used, exclusive, allowed):
    from scripts import probe_b3d_dual_source as probe

    device = {"name": "NVIDIA GeForce RTX 5080", "uuid": "GPU-example", "pci_bus_id": "00000000:01:00.0"}
    monkeypatch.setattr(probe, "nvidia_reading", lambda: (device, used))
    report = {"start_limit_mib": 2048}
    if allowed:
        probe.managed_start_gate(report, "measured", 0, exclusive=exclusive)
    else:
        with pytest.raises(RuntimeError, match="GPU background"):
            probe.managed_start_gate(report, "measured", 0, exclusive=exclusive)
    assert report["measured_checks"][0][1] == used
    assert report["nvidia_device"] == device


def test_nvidia_reading_rejects_ambiguous_devices(monkeypatch):
    from scripts import b3d_service_sampler as sampler

    row = "NVIDIA GeForce RTX 5080, GPU-example, 00000000:01:00.0, 2056"
    monkeypatch.setattr(sampler.subprocess, "check_output", lambda *a, **kw: row)
    identity, used = sampler.nvidia_reading()
    assert identity["uuid"] == "GPU-example" and used == 2056
    monkeypatch.setattr(sampler.subprocess, "check_output", lambda *a, **kw: row + "\n" + row)
    with pytest.raises(RuntimeError, match="Expected one NVIDIA GPU"):
        sampler.nvidia_reading()


def test_nvidia_memory_keeps_device_reported_free_memory(monkeypatch):
    from scripts import b3d_service_sampler as sampler

    row = "NVIDIA GeForce RTX 5080, GPU-example, 00000000:01:00.0, 16303, 2152, 13826"
    monkeypatch.setattr(sampler.subprocess, "check_output", lambda *args, **kwargs: row)
    assert sampler.nvidia_memory() == {
        "name": "NVIDIA GeForce RTX 5080",
        "uuid": "GPU-example",
        "pci_bus_id": "00000000:01:00.0",
        "total_mib": 16303,
        "used_mib": 2152,
        "free_mib": 13826,
    }


@pytest.mark.parametrize(
    ("used", "free", "uuid", "error"),
    [
        (2152, 13826, "GPU-test", None),
        (10239, 2048, "GPU-test", None),
        (10240, 2048, "GPU-test", "insufficient"),
        (2152, 2047, "GPU-test", "insufficient"),
        (12288, 4096, "GPU-test", "hard stop"),
        (2152, 13826, "GPU-other", "does not match"),
    ],
)
def test_daily_live_admission_boundary(used, free, uuid, error):
    from scripts.daily_gpu_admission import validate_live_reading

    reading = {
        "name": "NVIDIA GeForce RTX 5080",
        "uuid": uuid,
        "pci_bus_id": "00000000:01:00.0",
        "total_mib": 16303,
        "used_mib": used,
        "free_mib": free,
    }
    if error:
        with pytest.raises(RuntimeError, match=error):
            validate_live_reading(reading, "GPU-test")
    else:
        assert validate_live_reading(reading, "GPU-test")["uuid"] == uuid


def test_daily_admission_retries_preview_without_enqueuing(monkeypatch):
    from scripts import probe_managed_daily

    replies = iter(("MODEL_PROCESS_UNAVAILABLE", None, None))

    def call(operation, *, body):
        assert operation == "preview_prediction" and body["asset_ids"] == ["asset"]
        code = next(replies)
        if code:
            raise PVIError(code, "query not yet available", 503)
        return {}

    monkeypatch.setattr(probe_managed_daily.time, "sleep", lambda _: None)
    report = {}
    probe_managed_daily.warm_admission(
        SimpleNamespace(call=call),
        [{"profile_id": "wd"}, {"profile_id": "pixai"}],
        "asset",
        report,
        lambda: None,
    )
    assert report["admission"] == [
        {"profile_id": "wd", "error": "MODEL_PROCESS_UNAVAILABLE"},
        {"profile_id": "wd", "state": "READY"},
        {"profile_id": "pixai", "state": "READY"},
    ]


def test_daily_admission_rechecks_after_memory_rises(monkeypatch):
    from scripts import probe_managed_daily as probe

    post = iter((2057, 2047))
    warmups = []

    def pre(report, key, _timeout, _health, *, exclusive):
        assert exclusive
        report[key] = 1917

    monkeypatch.setattr(probe, "managed_start_gate", pre)
    monkeypatch.setattr(probe, "gpu_mib", lambda: next(post))
    monkeypatch.setattr(probe, "warm_admission", lambda *args: warmups.append(args[2]))
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    report = {"start_limit_mib": 2048}
    probe.admission_window(None, [], "asset", report, lambda: None)
    assert warmups == ["asset", "asset"]
    assert [r["post_admission_gpu_mib"] for r in report["admission_windows"]] == [2057, 2047]
