import json
from contextlib import closing
from uuid import uuid4

from sqlalchemy import text

from pvi_core.workflows.collection_storage import _prediction_bytes
from services.worker.main import run_worker


def test_collection_storage_reports_registered_originals_and_managed_files(container, client, source):
    photo = source / "blue.png"
    original_bytes = photo.stat().st_size
    registration = client.post(
        "/api/collections/local",
        json={"display_name": "示例合集", "root": str(source)},
        headers={"Idempotency-Key": "collection-storage-fixture"},
    )
    assert registration.status_code == 202
    library_id = registration.json()["library_id"]
    url = f"/api/collections/{library_id}/storage"
    assert client.get(url).json() == dict(original_bytes=0, thumbnail_bytes=0, preview_bytes=0, tag_result_bytes=0)
    run_worker(container, once=True)
    with container.store.read() as tx:
        sha, thumbnail = tx.connection.execute(text("SELECT sha256,thumbnail_ref FROM assets")).one()
    root = container.settings.data_dir
    thumbnail_bytes = (root / "thumbnails" / thumbnail).stat().st_size
    cache = root / "renditions-cache"
    cache.mkdir(exist_ok=True)
    key, digest = "a" * 64, "b" * 64
    data = {"asset_sha256": sha, "file": f"{key}-{digest}.bin"}
    manifest = cache / f"{key}.json"
    manifest.write_text(json.dumps({"data": data}), encoding="utf-8")
    content = cache / data["file"]
    content.write_bytes(b"preview")
    photo.rename(source / "moved.png")
    assert client.get(url).json() == {
        "original_bytes": original_bytes,
        "thumbnail_bytes": thumbnail_bytes,
        "preview_bytes": manifest.stat().st_size + content.stat().st_size,
        "tag_result_bytes": 0,
    }
    assert client.get(f"/api/collections/{uuid4()}/storage").status_code == 404


def test_prediction_storage_counts_loose_and_packed_results(tmp_path):
    import hashlib
    import sqlite3

    from pvi_core.vision.adapters.prediction_pack import PACK_ROOT, build_pack

    predictions = tmp_path / "tag-predictions"
    predictions.mkdir()
    record = b'{"tags":["blue"]}'
    digest = hashlib.sha256(record).hexdigest()
    loose = predictions / f"{digest}.json"
    loose.write_bytes(record)
    assert _prediction_bytes(tmp_path, {f"tag-predictions/{loose.name}"}) == len(record)

    pack_id = "a" * 32
    pack_dir = tmp_path / PACK_ROOT / pack_id
    pack_dir.parent.mkdir()
    build_pack(pack_dir, [loose], 1024)
    with closing(sqlite3.connect(pack_dir / "index.sqlite3")) as db:
        frame_bytes = db.execute("SELECT compressed_bytes FROM frames").fetchone()[0]
    assert _prediction_bytes(tmp_path, {f"{PACK_ROOT}/{pack_id}/{digest}.json"}) == frame_bytes



def test_collection_coverage_includes_zero_faces_and_deduplicates_same_content(container, client, source):
    (source / "duplicate.png").write_bytes((source / "blue.png").read_bytes())
    response = client.post(
        "/api/collections/local",
        json={"display_name": "coverage", "root": str(source)},
        headers={"Idempotency-Key": "coverage"},
    )
    assert response.status_code == 202, response.text
    run_worker(container, once=True)
    with container.store.write() as tx:
        asset_id = tx.connection.execute(text("SELECT asset_id FROM assets")).scalar_one()
        tx.connection.execute(text("INSERT INTO people_scans VALUES(:a,'fixture')"), {"a": asset_id})
    response = client.get("/api/collections/scan-coverage")
    assert response.status_code == 200, response.text
    row, = response.json()["items"]
    assert row["total"] == row["people_completed"] == 1
    assert row["tags_completed"] == 0 and row["models"] == []
