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
