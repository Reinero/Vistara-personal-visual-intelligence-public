import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from filelock import FileLock

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings, load_settings
from pvi_core.vision.model_process import ModelProcesses
from services.desktop.runtime_controller import offline, write_profile


@pytest.mark.skipif(os.name != "nt", reason="managed model processes are Windows-only")
def test_model_process_profile_roundtrip(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data",
        model_device_policy="AUTO",
        wd_allow_mixed_cuda=True,
        model_processes={
            "enabled": True,
            "wd_ort_root": str(tmp_path),
            "wd_cuda_bin": str(tmp_path),
            "wd_cudnn_bin": str(tmp_path),
        },
    )
    profile = write_profile(settings, tmp_path / "managed.toml")
    assert load_settings(profile) == settings


def test_previous_model_process_prevents_offline_maintenance(tmp_path):
    settings = Settings(data_dir=tmp_path)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    with FileLock(str(runtime / "model-gpu.lock")), pytest.raises(PVIError) as error:
        with offline(settings):
            pytest.fail("offline maintenance started while native job held the lock")
    assert error.value.code == "RUNTIME_BUSY"
    with offline(settings):
        pass


def test_admission_lock_contention_has_bounded_retryable_error(tmp_path):
    processes = ModelProcesses(Settings(data_dir=tmp_path))
    with processes.plan_lock, pytest.raises(PVIError) as error, processes.admitted_probe():
        pytest.fail("two native admission checks acquired ownership")
    assert (error.value.code, error.value.status) == ("MODEL_CHECK_BUSY", 503)


def test_task_heartbeat_retries_a_busy_database_but_stops_on_lost_lease():
    from services.worker.main import renew_claim

    outcomes = iter(("DATABASE_BUSY", None, "LEASE_LOST"))
    seen = []

    def heartbeat(job, token):
        assert (job, token) == ("job", "lease")
        code = next(outcomes)
        if code:
            raise PVIError(code, code)

    renew_claim(
        SimpleNamespace(heartbeat=heartbeat),
        {"job_id": "job", "lease_token": "lease"},
        SimpleNamespace(wait=seen.append),
        10,
    )
    assert seen == [10, 0.25, 10]


@pytest.mark.skipif(os.name != "nt", reason="uses Windows kill-on-close")
def test_owned_child_exits_when_owner_is_forcibly_terminated():
    root = Path(__file__).resolve().parents[1]
    script = """
import subprocess, sys
from pvi_core.vision.model_process import WindowsOwner
child = subprocess.Popen([sys._base_executable, '-c', 'import time; time.sleep(60)'])
owner = WindowsOwner(child)
print(child.pid, flush=True)
input()
"""
    with subprocess.Popen(
        [sys._base_executable, "-c", script],
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as owner:
        try:
            line = owner.stdout.readline()
            child = psutil.Process(int(line))
            assert child.ppid() == owner.pid
            owner.kill()
            owner.wait(timeout=5)
            child.wait(timeout=5)
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.wait(timeout=5)

def test_background_admission_uses_one_slow_child_and_reuses_input_only_once(monkeypatch):
    from threading import Event

    calls = []
    elapsed = 0

    def communicate(body, timeout):
        nonlocal elapsed
        calls.append((body, timeout))
        elapsed += timeout
        if elapsed < 16:
            raise subprocess.TimeoutExpired("model-plan", timeout)
        return b'{"decision":{"selected_device":"gpu"}}', None

    monkeypatch.setattr("pvi_core.vision.model_process.monotonic", lambda: elapsed)
    child = SimpleNamespace(communicate=communicate, args=["model-plan"])
    assert b'"gpu"' in ModelProcesses.read_plan(child, b"request\n", Event())
    assert calls[0] == (b"request\n", 1)
    assert calls[1:] == [(None, 1)] * 15


def test_admission_timeout_is_bounded_and_shutdown_interrupts(monkeypatch):
    from threading import Event

    stop = Event()
    elapsed = 0

    def communicate(_body, timeout):
        nonlocal elapsed
        elapsed += timeout
        raise subprocess.TimeoutExpired("model-plan", timeout)

    child = SimpleNamespace(communicate=communicate, args=["model-plan"])
    monkeypatch.setattr("pvi_core.vision.model_process.monotonic", lambda: elapsed)
    with pytest.raises(subprocess.TimeoutExpired):
        ModelProcesses.read_plan(child, b"request", None)
    assert elapsed == 12
    elapsed = 0
    with pytest.raises(subprocess.TimeoutExpired):
        ModelProcesses.read_plan(child, b"request", stop)
    assert elapsed == 45
    stop.set()
    with pytest.raises(PVIError) as error:
        ModelProcesses.read_plan(child, b"request", stop)
    assert error.value.code == "TASK_CANCELLED"
    assert elapsed == 45



def test_stopping_admission_during_native_wait_does_not_resend_input():
    from threading import Event

    stop = Event()
    seen = []

    def communicate(body, timeout):
        seen.append(body)
        if len(seen) == 2:
            stop.set()
        raise subprocess.TimeoutExpired("model-plan", timeout)

    child = SimpleNamespace(communicate=communicate, args=["model-plan"])
    with pytest.raises(PVIError, match="后台正在停止"):
        ModelProcesses.read_plan(child, b"request", stop)
    assert seen == [b"request", None]


@pytest.mark.skipif(os.name != "nt", reason="verifies Windows subprocess communicate resumption")
def test_real_child_can_answer_after_background_poll_interval():
    from threading import Event

    script = "import sys,time; request=sys.stdin.buffer.readline(); time.sleep(1.2); sys.stdout.buffer.write(request)"
    with subprocess.Popen(
        [sys._base_executable, "-I", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as child:
        try:
            assert ModelProcesses.read_plan(child, b"fixture-plan\n", Event()) == b"fixture-plan\n"
        finally:
            if child.poll() is None:
                child.kill()
