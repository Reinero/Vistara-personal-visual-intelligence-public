import http.client
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil
import pytest

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings
from services.agent.client import AgentClient
from services.desktop.runtime_controller import RuntimeController, initialize, write_profile


def until(check, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("condition did not become true before deadline")


@contextmanager
def short_http(payload=b'{"committed":true}'):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            data = payload
            self.send_response(200)
            self.send_header("Content-Length", str(len(data) + 20))
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = True

        do_GET = do_POST

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("write", [True, False])
def test_real_http_short_frame_is_not_success(tmp_path, monkeypatch, write):
    with short_http() as port:
        settings = Settings(data_dir=tmp_path / "data", api={"port": port})
        client = AgentClient(settings)
        monkeypatch.setattr(
            client.runtime, "core_session", lambda _: {"token": "fixture"}
        )
        with pytest.raises(PVIError) as caught:
            client.call(
                "register_library" if write else "libraries",
                **({"body": {}, "operation_key": "original"} if write else {}),
            )
        assert caught.value.code == ("RESULT_UNKNOWN" if write else "AGENT_READ_FAILED")
        if write:
            assert caught.value.details["operation_key"] == "original"


def test_incomplete_chunked_response_keeps_original_key(tmp_path, monkeypatch):
    client = AgentClient(Settings(data_dir=tmp_path / "data"))
    monkeypatch.setattr(client.runtime, "core_session", lambda _: {"token": "fixture"})

    class Broken:
        def open(self, *args, **kwargs):
            raise http.client.IncompleteRead(b"partial", 100)

    client.opener = Broken()
    with pytest.raises(PVIError) as caught:
        client.call("register_library", body={}, operation_key="original")
    assert caught.value.code == "RESULT_UNKNOWN" and caught.value.details["operation_key"] == "original"


def test_probe_rejects_short_but_valid_status_json(tmp_path):
    directory = tmp_path / "data"
    payload = json.dumps({"epoch": "epoch", "data_dir": str(directory)}).encode()
    with short_http(payload) as port:
        settings = Settings(data_dir=directory, api={"port": port})
        path = directory / "runtime/session.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"url": f"http://127.0.0.1:{port}", "epoch": "epoch", "token": "fixture"}))
        assert RuntimeController().probe(settings) is None


def test_worker_heartbeat_is_published_only_after_exclusive_lock(container):
    from filelock import FileLock, Timeout

    from services.worker.main import run_worker

    acquired = []
    with FileLock(str(container.settings.data_dir / "runtime/worker.lock"), timeout=0):
        with pytest.raises(Timeout):
            run_worker(container, once=True, on_acquired=lambda: acquired.append(True))
    assert acquired == []


def test_runtime_retirement_cannot_clear_new_owner_or_generation(container):
    store = container.store
    epoch = store.begin_epoch()
    store.touch_runtime("worker", "current", epoch, "config")
    store.retire_runtime("worker", epoch, "old-owner")
    assert store.worker_online()
    newer = store.begin_epoch()
    store.touch_runtime("worker", "new-owner", newer, "config")
    store.retire_runtime("worker", epoch)
    assert store.worker_online()
    store.retire_runtime("worker", newer, "new-owner")
    assert not store.worker_online()


def test_direct_cli_start_refuses_worker_lock_without_changing_epoch(container, tmp_path):
    from filelock import FileLock

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        container.settings.api.port = sock.getsockname()[1]
    config = write_profile(container.settings, tmp_path / "locked.toml")
    epoch = container.store.begin_epoch()
    runtime = container.settings.data_dir / "runtime"
    session = runtime / "session.json"
    session.write_text("fixture previous session")
    stop_file = runtime / "stop.request"
    stop_file.write_text("fixture previous stop request")
    with FileLock(str(runtime / "worker.lock"), timeout=0):
        result = subprocess.run(
            [sys.executable, "-m", "services.cli.main", "start", "--config", str(config)],
            capture_output=True,
            text=True,
            timeout=15,
        )
    assert result.returncode == 1 and "RUNTIME_BUSY" in result.stderr
    assert container.store.epoch() == epoch
    assert session.read_text() == "fixture previous session"
    assert stop_file.read_text() == "fixture previous stop request"


@pytest.fixture
def live_backend(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(data_dir=tmp_path / "runtime", api={"port": port})
    initialize(settings)
    config = write_profile(settings, tmp_path / "backend.toml")
    controller = RuntimeController()
    workers = []
    try:
        controller.start(config)
        until(lambda: (controller.probe(settings) or {}).get("status", {}).get("worker_online"))
        workers.extend(psutil.Process(controller.child.pid).children(recursive=True))
        yield controller, settings, config
    finally:
        if controller.child and controller.child.poll() is None:
            controller.stop(settings)
            controller.child.wait(timeout=10)
        # Only Popen descendants captured while our own fixture supervisor was alive.
        for worker in workers:
            try:
                if worker.is_running():
                    worker.terminate()
                    worker.wait(timeout=10)
            except psutil.NoSuchProcess:
                # An owned worker can finish between the check and termination.
                pass


def test_supervisor_crash_releases_owned_worker_and_can_restart(live_backend):
    controller, settings, config = live_backend
    previous = controller.probe(settings)["status"]["epoch"]
    children = psutil.Process(controller.child.pid).children(recursive=True)
    assert children
    actual = [p for p in children if "services.cli.main" in p.cmdline()]
    (actual[-1] if actual else psutil.Process(controller.child.pid)).kill()
    controller.child.wait(timeout=10)
    until(lambda: all(not child.is_running() for child in children), timeout=8)
    restarted = controller.start(config)
    assert restarted["status"]["epoch"] != previous
    until(lambda: controller.probe(settings)["status"]["worker_online"])


def test_worker_and_supervisor_survive_publication_length_write_lock(live_backend):
    controller, settings, _ = live_backend
    db = settings.data_dir / "db/pvi.sqlite3"

    def heartbeat():
        with sqlite3.connect(db) as reader:
            return reader.execute(
                "SELECT instance_id, heartbeat_at FROM runtime_instances WHERE role='worker'"
            ).fetchone()

    previous = until(heartbeat)
    with sqlite3.connect(db) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            time.sleep(6.2)  # Exceeds the SQLite connection's five-second write timeout.
        finally:
            writer.rollback()

    def recovered():
        entry = heartbeat()
        return entry and entry[0] == previous[0] and entry[1] > previous[1]

    until(recovered)
    assert controller.probe(settings)["status"]["worker_online"]
