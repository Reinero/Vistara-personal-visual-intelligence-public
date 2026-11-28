import errno
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_visual_search import add, configured

from pvi_core.kernel.types import PVIError
from services.api.app import create_app
from services.worker.main import run_worker


@pytest.mark.parametrize("boundary", ["encode", "register", "activate"])
def test_abrupt_process_exit_preserves_active_and_recovers(tmp_path, boundary):
    c = configured(tmp_path)
    _, job = add(c, tmp_path / "red", "red")
    old = job["checkpoint"]["generation_id"]
    c.search.activate(old, 0)
    with c.store.write() as tx:
        pending = c.indexing.queue(tx)
        # Force an actual encode rather than all-cache reuse.
        tx.connection.execute(text("DELETE FROM embeddings"))
    code = """
import os, sys
from pathlib import Path
from test_visual_search import configured
from services.worker.main import run_worker
c = configured(Path(sys.argv[1]))
boundary = sys.argv[2]
if boundary == 'encode':
    encoder = c.indexing.desired_encoder()
    encoder.images = lambda images: os._exit(17)
    c.indexing.desired_encoder = lambda: encoder
elif boundary == 'register':
    original = c.search.commit_generation
    def crash(tx, prepared):
        original(tx, prepared)
        os._exit(17)
    c.search.commit_generation = crash
else:
    with c.store.write() as tx:
        active = c.store.active(tx)
        c.store.activate(tx, active['artifact_id'], active['revision'])
        os._exit(17)
run_worker(c, once=True)
"""
    import os

    env = dict(os.environ, PYTHONPATH=str(Path(__file__).parent))
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), boundary],
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=30,
    )
    assert result.returncode == 17
    assert c.search.status()["generation_id"] == old
    assert c.search.status()["index_revision"] == 1
    assert c.search.query(text_value="red")["returned_count"] == 1
    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE jobs SET lease_until=:t WHERE state='RUNNING'"), {"t": time.time() - 1}
        )
    run_worker(c, once=True)
    with c.store.read() as tx:
        assert c.jobs.get(tx, pending["job_id"])["state"] == "SUCCEEDED"
    assert c.search.status()["generation_id"] == old
    c.store.engine.dispose()


def test_disk_full_does_not_publish_candidate(tmp_path, monkeypatch):
    c = configured(tmp_path)
    _, job = add(c, tmp_path / "red", "red")
    old = job["checkpoint"]["generation_id"]
    c.search.activate(old, 0)
    with c.store.write() as tx:
        pending = c.indexing.queue(tx)
    original_open = Path.open

    def fail_index_write(path, *args, **kwargs):
        if path.name == "vectors.npy" and args and args[0] == "wb":
            raise OSError(errno.ENOSPC, "injected disk full")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_index_write)
    run_worker(c, once=True)
    with c.store.read() as tx:
        result = c.jobs.get(tx, pending["job_id"])
    assert result["state"] == "FAILED" and result["error"]["code"] == "DISK_FULL"
    assert c.search.query(text_value="red")["generation_id"] == old
    c.store.engine.dispose()


def test_catalog_change_during_build_rejects_stale_generation(tmp_path, monkeypatch):
    c = configured(tmp_path)
    _, job = add(c, tmp_path / "red", "red")
    old = job["checkpoint"]["generation_id"]
    c.search.activate(old, 0)
    original = c.search.prepare_generation

    def changed(*args):
        prepared = original(*args)
        with c.store.write() as tx:
            c.store.bump(tx, "catalog")
        return prepared

    monkeypatch.setattr(c.search, "prepare_generation", changed)
    with c.store.write() as tx:
        pending = c.indexing.queue(tx)
    run_worker(c, once=True)
    with c.store.read() as tx:
        assert c.jobs.get(tx, pending["job_id"])["error"]["code"] == "SNAPSHOT_CHANGED"
    assert c.search.status()["generation_id"] == old
    c.store.engine.dispose()


def test_missing_model_degrades_search_but_keeps_library_and_recovers(tmp_path, monkeypatch):
    c = configured(tmp_path)
    _, job = add(c, tmp_path / "red", "red")
    c.search.activate(job["checkpoint"]["generation_id"], 0)
    factory = c.search.factory

    def missing(path):
        raise PVIError("MODEL_ARTIFACT_INVALID", "Missing local weights", 503)

    monkeypatch.setattr(c.search, "factory", missing)
    with TestClient(create_app(c, "fault")) as api:
        api.headers["Authorization"] = "Bearer fault"
        before = api.get("/api/state/revisions").json()["capability_revision"]
        assert api.post("/api/search/visual", json={"text": "red"}).status_code == 503
        caps = api.get("/api/capabilities").json()
        assert not caps["features"]["search.visual"]["available"]
        assert caps["features"]["search.visual"]["reason_code"] == "MODEL_ARTIFACT_INVALID"
        assert caps["capability_revision"] > before
        assert len(api.get("/api/assets").json()["items"]) == 1
        monkeypatch.setattr(c.search, "factory", factory)
        assert api.post("/api/search/visual", json={"text": "red"}).status_code == 200
        assert api.get("/api/capabilities").json()["features"]["search.visual"]["available"]
    c.store.engine.dispose()
