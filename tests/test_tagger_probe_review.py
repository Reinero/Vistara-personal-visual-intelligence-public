import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import tagger_probe_support as support


@pytest.mark.parametrize("failure", ["timeout", "missing", "malformed", "nonzero"])
def test_gpu_monitor_errors_fail_closed(tmp_path, monkeypatch, failure):
    report = {"peak_rss_bytes": 0}
    path = tmp_path / "report.json"
    codes = []
    monitor = support.ProbeMonitor("pixai", report, path, exit_process=codes.append)

    def fail(*a, **k):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("nvidia-smi", 5)
        if failure == "missing":
            raise FileNotFoundError("nvidia-smi")
        return SimpleNamespace(returncode=1 if failure == "nonzero" else 0, stdout="N/A")

    monkeypatch.setattr(support.subprocess, "run", fail)
    monitor._loop(monitor._gpu_sample, 0)
    assert codes == [89] and json.loads(path.read_text())["status"] == "RESOURCE_MONITOR_FAILED"
    with pytest.raises(RuntimeError):
        monitor.stop()


def test_monitor_still_stops_when_report_disk_fails(tmp_path, monkeypatch):
    codes = []
    monitor = support.ProbeMonitor(
        "wd", {"peak_rss_bytes": 0}, tmp_path / "report.json", exit_process=codes.append
    )

    def full(*a):
        raise OSError("disk full")

    monkeypatch.setattr(support, "atomic_report", full)
    with pytest.raises(OSError):
        monitor._fail("RESOURCE_STOP", "synthetic", 88)
    assert codes == [88] and monitor.failed


@pytest.mark.parametrize("kind", ["rss", "timeout", "gpu"])
def test_resource_budgets_are_enforced(tmp_path, monkeypatch, kind):
    codes = []
    monitor = support.ProbeMonitor(
        "pixai", {"peak_rss_bytes": 0}, tmp_path / "report.json", exit_process=codes.append
    )
    if kind == "gpu":
        monkeypatch.setattr(
            support.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="13000")
        )
        monitor._gpu_sample()
    else:
        monkeypatch.setattr(
            support.psutil,
            "Process",
            lambda: SimpleNamespace(
                memory_info=lambda: SimpleNamespace(rss=17 * 1024**3 if kind == "rss" else 1)
            ),
        )
        if kind == "timeout":
            monitor.step("predict", -1)
        monitor._rss_sample()
    assert codes == [88] and monitor.report["status"] == "RESOURCE_STOP"


def test_monitor_records_samples_and_atomic_report(tmp_path):
    report = {"peak_rss_bytes": 0}
    monitor = support.ProbeMonitor("wd", report, tmp_path / "result.json")
    monitor.start()
    monitor.stop()
    assert report["rss_samples"] >= 1 and report["peak_rss_bytes"] > 0
    support.atomic_report(tmp_path / "result.json", report)
    assert json.loads((tmp_path / "result.json").read_text()) == report
    assert not (tmp_path / "result.tmp").exists()


def test_guards_survive_optimized_python():
    result = subprocess.run(
        [
            sys.executable,
            "-O",
            "-c",
            "from scripts.tagger_probe_support import check; check(False, 'scope denied')",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0 and "scope denied" in result.stderr


def test_changed_declaration_never_rewrites_registered_bundle(tmp_path):
    path = tmp_path / "labels.json"
    support.write_immutable(path, b"original labels")
    support.write_immutable(path, b"original labels")
    with pytest.raises(RuntimeError):
        support.write_immutable(path, b"changed labels")
    assert path.read_bytes() == b"original labels"
