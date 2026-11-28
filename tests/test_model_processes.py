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
