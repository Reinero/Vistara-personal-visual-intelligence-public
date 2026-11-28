import hashlib
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import Settings
from services.api.app import create_app
from services.worker.main import run_worker

np = pytest.importorskip("numpy")


class TestEncoder:
    __test__ = False
    dimension = 3

    def __init__(self, path):
        self.model_path = str(path)
        self.fingerprint = hashlib.sha256(str(path).encode()).hexdigest()

    def images(self, images):
        vectors = []
        for data in images:
            with Image.open(io.BytesIO(data)) as im:
                v = np.asarray(im.convert("RGB")).mean(axis=(0, 1)) + 1
            vectors.append(v / np.linalg.norm(v))
        return np.asarray(vectors, dtype=np.float32)

    def text(self, value):
        return np.asarray([1, 0, 0], dtype=np.float32), False


def configured(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data",
        modules={"vision": True},
        encoder={"weights_path": str(tmp_path / "model"), "experimental": True},
    )
    return build(settings, initialize=True, encoder_factory=TestEncoder)


def add(c, path, color):
    path.mkdir()
    Image.new("RGB", (32, 32), color).save(path / "picture.png")
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(path), color)
        job = c.workflows.queue(tx, lib["library_id"], True)
    run_worker(c, once=True)
    with c.store.read() as tx:
        return lib, c.jobs.get(tx, job["job_id"])


def test_global_generation_filter_activation_and_similarity(tmp_path):
    c = configured(tmp_path)
    a, j1 = add(c, tmp_path / "red", "red")
    assert j1["state"] == "SUCCEEDED", j1
    b, j2 = add(c, tmp_path / "blue", "blue")
    assert j2["state"] == "SUCCEEDED", j2
    generation = j2["checkpoint"]["generation_id"]
    with c.store.read() as tx:
        assert c.search.indexes.get(tx, generation)["asset_count"] == 2
    c.search.activate(generation, 0)
    result = c.search.query(text_value="red")
    assert len(result["results"]) == 2
    with c.store.read() as tx:
        assert result["capability_revision"] == c.store.revision(tx, "capability")
    red = result["results"][0]["asset_id"]
    similar = c.search.query(asset_id=red)
    assert len(similar["results"]) == 1 and similar["results"][0]["asset_id"] != red
    filtered = c.search.query(text_value="red", library_ids=[b["library_id"]])
    assert len(filtered["results"]) == 1 and filtered["results"][0]["asset_id"] != red
    with c.store.write() as tx:
        c.workflows.set_enabled(tx, b["library_id"], False, b["revision"])
    assert len(c.search.query(text_value="red")["results"]) == 1
    with pytest.raises(PVIError, match="changed"):
        c.search.activate(generation, 0)
    c.store.engine.dispose()


def test_index_corruption_and_cancel_do_not_replace_active(tmp_path):
    c = configured(tmp_path)
    _, job = add(c, tmp_path / "red", "red")
    gid = job["checkpoint"]["generation_id"]
    c.search.activate(gid, 0)
    with c.store.write() as tx:
        queued = c.indexing.queue(tx)
        c.jobs.cancel(tx, queued["job_id"])
    run_worker(c, once=True)
    assert c.search.status()["generation_id"] == gid
    for _, matrix, _ in c.search._loaded.values():
        matrix._mmap.close()
    c.search._loaded.clear()
    (c.settings.data_dir / "indexes" / gid / "vectors.npy").write_bytes(b"corrupt")
    with pytest.raises(PVIError, match="integrity"):
        c.search.query(text_value="red")
    c.store.engine.dispose()


def test_search_api_real_contract_with_test_only_encoder(tmp_path):
    c = configured(tmp_path)
    _, job = add(c, tmp_path / "red", "red")
    gid = job["checkpoint"]["generation_id"]
    with TestClient(create_app(c, "test")) as api:
        api.headers["Authorization"] = "Bearer test"
        body = {"expected_index_revision": 0}
        headers = {"Idempotency-Key": "activate"}
        first = api.post(f"/api/indexes/{gid}/activate", json=body, headers=headers)
        assert first.status_code == 200, first.text
        assert api.get("/api/state/revisions").json()["index_revision"] == 1
        assert api.post(f"/api/indexes/{gid}/activate", json=body, headers=headers).json() == first.json()
        result = api.post("/api/search/visual", json={"text": "red", "preference": {"enabled": True}})
        assert result.status_code == 200, result.text
        assert result.json()["returned_count"] == 1
        assert "PREFERENCE_UNAVAILABLE" in result.json()["warnings"]
        assert (
            api.post("/api/search/visual", json={"text": "red", "filter_query": "user:x"}).status_code == 503
        )
        assert api.post("/api/search/visual", json={"text": "red", "top_k": 101}).status_code == 422
    c.store.engine.dispose()


def test_backup_restores_active_index_and_vectors(tmp_path):
    c = configured(tmp_path)
    _, job = add(c, tmp_path / "red", "red")
    gid = job["checkpoint"]["generation_id"]
    c.search.activate(gid, 0)
    op = maintenance()
    op.backup(c.store, c.settings.data_dir, tmp_path / "backup")
    op.restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(
        c.settings.model_copy(update={"data_dir": tmp_path / "restored"}), encoder_factory=TestEncoder
    )
    assert restored.search.status()["generation_id"] == gid
    assert restored.search.query(text_value="red")["returned_count"] == 1
    c.store.engine.dispose()
    restored.store.engine.dispose()
