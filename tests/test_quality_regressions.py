import hashlib
import json
import threading
import time

from filelock import FileLock
from PIL import Image
from sqlalchemy import text
from typer.testing import CliRunner

from services.cli.main import app
from services.worker.main import run_worker


def test_completed_item_changed_during_interruption_is_reprocessed(container, source):
    with container.store.write() as tx:
        lib = container.assets.register(tx, str(source), "test")
        pending = container.workflows.queue(tx, lib["library_id"], True)
    job = container.jobs.claim("old")
    path = source / "blue.png"
    key = "SCAN:" + hashlib.sha256(str(path).encode()).hexdigest()
    info = container.assets.inspect(path, source)
    with container.store.write() as tx:
        aid = container.assets.record(tx, lib["library_id"], path, info, job["lease_token"])
        container.jobs.item(tx, job["job_id"], job["lease_token"], key, "SUCCEEDED", asset_id=aid)
        container.jobs.checkpoint(
            tx, job["job_id"], job["lease_token"], {"processed": 1, "succeeded": 1, "failed": 0, "skipped": 0}
        )
        tx.connection.execute(text("UPDATE jobs SET lease_until=:t"), {"t": time.time() - 1})
    Image.new("RGB", (80, 60), "red").save(path)
    resumed = container.jobs.claim("new")
    container.workflows.run(resumed, threading.Event())
    with container.store.read() as tx:
        latest = container.jobs.get(tx, pending["job_id"])
        rows = container.assets.list_assets(tx, [], False, "imported_desc", None, 50)["items"]
        actual = container.assets.detail(tx, rows[0]["asset_id"])
    assert latest["state"] == "SUCCEEDED"
    assert latest["checkpoint"]["processed"] == 1 and latest["checkpoint"]["succeeded"] == 1
    assert actual["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert actual["asset_id"] != aid


def test_incremental_scan_rebuilds_missing_thumbnail(container, source):
    with container.store.write() as tx:
        lib = container.assets.register(tx, str(source), "test")
        container.workflows.queue(tx, lib["library_id"])
    run_worker(container, once=True)
    thumb = next((container.settings.data_dir / "thumbnails").rglob("*.png"))
    thumb.unlink()
    with container.store.write() as tx:
        container.workflows.queue(tx, lib["library_id"])
    run_worker(container, once=True)
    assert thumb.exists()


def test_init_respects_orphan_worker_lock(container, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("data_dir=" + json.dumps(container.settings.data_dir.as_posix()), encoding="utf-8")
    with FileLock(str(container.settings.data_dir / "runtime" / "worker.lock"), timeout=0):
        result = CliRunner().invoke(app, ["init", "--config", str(config)])
    assert result.exit_code != 0


def test_job_cursor_handles_equal_timestamps(container, source):
    with container.store.write() as tx:
        lib = container.assets.register(tx, str(source), "test")
        ids = []
        for _ in range(3):
            job = container.workflows.queue(tx, lib["library_id"])
            ids.append(job["job_id"])
            container.jobs.cancel(tx, job["job_id"])
        tx.connection.execute(text("UPDATE jobs SET created_at='2026-10-22T00:00:00+00:00'"))
    seen = []
    cursor = None
    with container.store.read() as tx:
        while True:
            page = container.jobs.list(tx, cursor, 1)
            seen.extend(j["job_id"] for j in page["items"])
            cursor = page["next_cursor"]
            if not cursor:
                break
    assert set(seen) == set(ids) and len(seen) == 3
