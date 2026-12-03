from services.desktop.runtime_controller import RuntimeController, write_profile
from pathlib import Path
import httpx
import socket
import os
import hashlib
import shutil
import threading
import time

import pytest
from PIL import Image
from sqlalchemy import text

from pvi_core.kernel.types import PVIError
from services.worker.main import run_worker


def register(c, source):
    with c.store.write() as tx:
        return c.assets.register(tx, str(source), "test")


def scan(c, library):
    with c.store.write() as tx:
        job = c.workflows.queue(tx, library["library_id"])
    run_worker(c, once=True)
    with c.store.read() as tx:
        return c.jobs.get(tx, job["job_id"])


def assets(c):
    with c.store.read() as tx:
        return c.assets.repository.list_assets(tx, [], False, "imported_desc", None, 200)["items"]


def test_duplicate_paths_rescan_move_and_content_replacement(container, source):
    original = hashlib.sha256((source / "blue.png").read_bytes()).hexdigest()
    shutil.copy2(source / "blue.png", source / "copy.png")
    library = register(container, source)
    assert scan(container, library)["state"] == "SUCCEEDED"
    first_id = assets(container)[0]["asset_id"]
    assert len(assets(container)) == 1
    assert scan(container, library)["state"] == "SUCCEEDED"
    (source / "blue.png").rename(source / "moved.png")
    scan(container, library)
    assert assets(container)[0]["asset_id"] == first_id
    assert hashlib.sha256((source / "moved.png").read_bytes()).hexdigest() == original
    Image.new("RGB", (80, 60), "red").save(source / "copy.png")
    scan(container, library)
    assert len(assets(container)) == 2
    assert first_id in [a["asset_id"] for a in assets(container)]


def test_large_broken_animated_and_video_isolation(container, source):
    (source / "large.jpg").write_bytes(b"x" * 4097)
    (source / "broken.jpg").write_bytes(b"invalid image")
    (source / "movie.mp4").write_bytes(b"video must not be decoded")
    Image.new("RGB", (20, 20), "red").save(
        source / "animated.png",
        save_all=True,
        append_images=[Image.new("RGB", (20, 20), "green")],
        duration=100,
        loop=0,
    )
    library = register(container, source)
    job = scan(container, library)
    assert job["state"] == "PARTIAL"
    assert job["checkpoint"] == {"processed": 5, "succeeded": 1, "failed": 3, "skipped": 1}
    with container.store.read() as tx:
        codes = {i["error_code"] for i in container.jobs.items(tx, job["job_id"])["items"]}
    assert {
        "FILE_TOO_LARGE",
        "IMAGE_DECODE_FAILED",
        "UNSUPPORTED_FORMAT",
        "ANIMATED_IMAGE_UNSUPPORTED",
    } <= codes


def test_missing_root_does_not_mark_all_files_missing(container, source):
    library = register(container, source)
    scan(container, library)
    source.rename(source.with_name("offline"))
    job = scan(container, library)
    assert job["state"] == "FAILED"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT status FROM asset_files")).scalar_one() == "AVAILABLE"


def test_original_changed_is_never_served_as_old_asset(container, source):
    library = register(container, source)
    scan(container, library)
    identity = assets(container)[0]["asset_id"]
    Image.new("RGB", (80, 60), "red").save(source / "blue.png")
    with pytest.raises(PVIError, match="File bytes changed"):
        container.assets.original(identity)
    assert assets(container) == []


def test_queued_cancel_and_busy_library(container, source):
    library = register(container, source)
    with container.store.write() as tx:
        job = container.workflows.queue(tx, library["library_id"])
    with pytest.raises(PVIError, match="active scan"):
        with container.store.write() as tx:
            container.workflows.set_enabled(tx, library["library_id"], False, library["revision"])
    with container.store.write() as tx:
        assert container.jobs.cancel(tx, job["job_id"])["state"] == "CANCELLED"
    run_worker(container, once=True)
    assert assets(container) == []


def test_expired_lease_fences_old_worker_and_resumes(container, source):
    library = register(container, source)
    with container.store.write() as tx:
        container.workflows.queue(tx, library["library_id"])
    old = container.jobs.claim("old")
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE jobs SET lease_until=:n"), {"n": time.time() - 1})
    new = container.jobs.claim("new")
    assert new["attempts"] == 2
    with pytest.raises(PVIError, match="lease"):
        with container.store.write() as tx:
            container.jobs.item(tx, old["job_id"], old["lease_token"], "bad", "SUCCEEDED")
    container.workflows.run(new, threading.Event())
    assert len(assets(container)) == 1


def test_enable_requires_reverification(container, source):
    library = register(container, source)
    scan(container, library)
    with container.store.write() as tx:
        disabled = container.workflows.set_enabled(tx, library["library_id"], False, library["revision"])
    assert assets(container) == []
    with container.store.write() as tx:
        container.workflows.set_enabled(tx, library["library_id"], True, disabled["revision"])
    assert assets(container) == []
    scan(container, library)
    assert len(assets(container)) == 1


def test_visibility_corruption_fails_closed(container, source):
    library = register(container, source)
    scan(container, library)
    identity = assets(container)[0]["asset_id"]
    with container.store.write() as tx:
        tx.connection.execute(text("DELETE FROM asset_visibility WHERE asset_id=:a"), {"a": identity})
    assert assets(container) == []
    with pytest.raises(PVIError, match="visibility"):
        container.assets.original(identity)


def test_runtime_epoch_fences_old_task(container, source):
    library = register(container, source)
    container.store.begin_epoch()
    with container.store.write() as tx:
        container.workflows.queue(tx, library["library_id"])
    old = container.jobs.claim("old-runtime")
    container.store.begin_epoch()
    with pytest.raises(PVIError, match="lease"):
        with container.store.write() as tx:
            container.jobs.guard(tx, old["job_id"], old["lease_token"])
    new = container.jobs.claim("new-runtime")
    assert new["lease_token"] != old["lease_token"]


@pytest.mark.parametrize("action", ["shutdown", "cancel"])
def test_desktop_shutdown_and_reopen_during_scan(container, source, tmp_path, monkeypatch, action):
    Image.new("RGB", (80, 60), "red").save(source / "removed.png")
    library = register(container, source)
    assert scan(container, library)["state"] == "SUCCEEDED"
    (source / "removed.png").unlink()
    Image.new("RGB", (80, 60), "green").save(source / "new.png")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = container.settings.model_copy(update={"api": container.settings.api.model_copy(update={"port": port})})
    profile = write_profile(settings, tmp_path / "profile.toml")
    gate = tmp_path / "first-item-committed"
    release = tmp_path / "release"
    # Hold the real worker between durable file commits. Its normal runtime monitor
    # observes the shutdown request and releases this gate through the stop event.
    (tmp_path / "sitecustomize.py").write_text(
        f"""from pathlib import Path
import time
from pvi_core.workflows.ingest import LibraryWorkflows
run = LibraryWorkflows.run
gate = Path({str(gate)!r})
release = Path({str(release)!r})

def gated(self, job, stopping):
    if gate.exists():
        return run(self, job, stopping)
    walk = self.assets.walk
    def paused(root):
        paths = iter(walk(root))
        yield next(paths)
        gate.touch()
        deadline = time.monotonic() + 15
        while not release.exists() and not stopping.wait(0.02):
            if time.monotonic() > deadline:
                raise RuntimeError("scan test gate timed out")
        yield from paths
    self.assets.walk = paused
    try:
        return run(self, job, stopping)
    finally:
        self.assets.walk = walk
LibraryWorkflows.run = gated
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(tmp_path), str(Path(__file__).resolve().parents[1]))))
    controller = RuntimeController()

    def wait_for(check):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if result := check():
                return result
            time.sleep(0.05)
        pytest.fail("timed out waiting for isolated scan")

    def read_job():
        with container.store.read() as tx:
            return container.jobs.get(tx, identity)

    def statuses():
        with container.store.read() as tx:
            return {
                Path(path).name: status
                for path, status in tx.connection.execute(text("SELECT normalized_path,status FROM asset_files"))
            }

    try:
        initial = controller.start(profile)
        session = controller.core_session(settings)
        base, token = session["origin"], session["token"]
        ticket = initial["url"].split("#ticket=")[1]
        with httpx.Client(base_url=base, headers={"Authorization": "Bearer " + token}, trust_env=False) as api:
            queued = api.post("/api/libraries/scan", json={"library_id": library["library_id"]},
                              headers={"Idempotency-Key": "scan"})
            assert queued.status_code == 202, queued.text
            identity = queued.json()["job_id"]
            wait_for(gate.exists)
            assert read_job()["checkpoint"]["processed"] == 1
            assert set(statuses().values()) == {"AVAILABLE"}
            if action == "cancel":
                response = api.post(f"/api/jobs/{identity}/cancel", json={}, headers={"Idempotency-Key": "cancel"})
                assert response.status_code == 200, response.text
                release.touch()
                wait_for(lambda: read_job()["state"] == "CANCELLED")
            assert api.post("/ui-session", headers={"Origin": base, "Authorization": "Bearer " + ticket}).status_code == 204
            assert api.post("/api/pvi/shutdown", headers={"Origin": base, "X-PVI-Action": "shutdown"}).status_code == 202
        assert controller.child.wait(timeout=15) == 0
        stopped = read_job()
        assert stopped["state"] == ("RUNNING" if action == "shutdown" else "CANCELLED")
        assert set(statuses().values()) == {"AVAILABLE"}
        reopened = controller.start(profile)
        assert reopened["status"]["epoch"] != initial["status"]["epoch"]
        if action == "shutdown":
            wait_for(lambda: read_job()["state"] == "SUCCEEDED")
            assert read_job()["attempts"] == 2
            assert read_job()["checkpoint"] == {"processed": 2, "succeeded": 2, "failed": 0, "skipped": 0}
            assert statuses() == {"blue.png": "AVAILABLE", "new.png": "AVAILABLE", "removed.png": "MISSING"}
        else:
            # Let the reopened worker claim a sentinel job to prove it passed
            # through normal lease recovery while leaving the cancelled job alone.
            sentinel_source = tmp_path / "sentinel"
            sentinel_source.mkdir()
            sentinel_library = register(container, sentinel_source)
            with container.store.write() as tx:
                sentinel = container.workflows.queue(tx, sentinel_library["library_id"])["job_id"]

            def sentinel_finished():
                with container.store.read() as tx:
                    return container.jobs.get(tx, sentinel)["state"] == "SUCCEEDED"

            wait_for(sentinel_finished)
            assert read_job()["state"] == "CANCELLED"
            assert read_job()["attempts"] == 1
            assert read_job()["checkpoint"] == stopped["checkpoint"]
            assert set(statuses().values()) == {"AVAILABLE"}
    finally:
        release.touch()
        if controller.child and controller.child.poll() is None:
            controller.stop(settings)
