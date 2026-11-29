from array import array
from uuid import uuid4

from PIL import Image
from sqlalchemy import text

from pvi_core.platform.config import default_data_dir
from scripts.synthetic_tagger import register_synthetic_tagger
from services.worker.main import run_worker


def register(client, container, source, name):
    response = client.post(
        "/api/collections/local", json={"root": str(source), "display_name": name},
        headers={"Idempotency-Key": name},
    )
    assert response.status_code == 202
    run_worker(container, once=True)
    return response.json()["library_id"]


def cleanup_url(library, stage):
    return f"/api/collections/{library}/storage/cleanup/{stage}"


def test_people_cleanup_preserves_shared_face_and_originals(container, client, source, tmp_path):
    Image.new("RGB", (80, 60), "red").save(source / "red.png")
    another = tmp_path / "other"
    another.mkdir()
    copied = (source / "blue.png").read_bytes()
    (another / "blue.png").write_bytes(copied)
    target = register(client, container, source, "target")
    other = register(client, container, another, "other")
    with container.store.write() as tx:
        db = tx.connection
        shared = db.execute(text("SELECT asset_id FROM asset_files WHERE library_id=:id"), {"id": other}).scalar_one()
        exclusive = db.execute(text("SELECT asset_id FROM assets WHERE asset_id<>:id"), {"id": shared}).scalar_one()
        for pos, asset in enumerate((shared, exclusive)):
            db.execute(text("INSERT INTO people_scans VALUES(:a,'fixture')"), {"a": asset})
            db.execute(text("INSERT INTO people_faces VALUES(:p,:a,:a,'[0,0,1,1]',X'01',X'00')"), {
                "a": asset, "p": pos,
            })
        db.execute(text("UPDATE people_index SET distances=:d"), {"d": array("f", [0, 1, 1, 0]).tobytes()})
    preview = client.post(cleanup_url(target, "preview"), json={"kind": "people"}).json()
    assert preview["face_count"] == preview["shared_assets"] == 1
    body = {"kind": "people", "preview": preview["preview"]}
    assert client.post(cleanup_url(other, "confirm"), json=body, headers={"Idempotency-Key": "wrong"}).status_code == 409
    reply = client.post(cleanup_url(target, "confirm"), json=body, headers={"Idempotency-Key": "face-cleanup"})
    assert reply.status_code == 200, reply.text
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT asset_id FROM people_scans")).scalars().all() == [shared]
        assert tx.connection.execute(text("SELECT asset_id FROM people_faces")).scalars().all() == [shared]
        assert tx.connection.execute(text("SELECT count(*) FROM assets")).scalar_one() == 2
    assert (source / "blue.png").read_bytes() == (another / "blue.png").read_bytes() == copied
    assert (source / "red.png").is_file()


def test_prediction_cleanup_reclaims_loose_file(container, client, source, tmp_path):
    library = register(client, container, source, "tag-target")
    model, _, _ = register_synthetic_tagger(container, tmp_path, label_count=2)
    fingerprint = model["fingerprint"]
    with container.store.write() as tx:
        asset_id = tx.connection.execute(text("SELECT asset_id FROM assets")).scalar_one()
        asset = container.assets.detail(tx, asset_id)
        manifest = container.taggers.manifest(tx, fingerprint)
        row = container.taggers.prepare_output(asset, fingerprint, manifest, [0.2, 0.8])
        container.taggers.save(tx, row)
    artifact = container.settings.data_dir / row["output_ref"]
    size = artifact.stat().st_size
    preview = client.post(cleanup_url(library, "preview"), json={"kind": "tags"}).json()
    assert preview["removable_results"] == 1
    reply = client.post(cleanup_url(library, "confirm"), json={"kind": "tags", "preview": preview["preview"]},
                        headers={"Idempotency-Key": str(uuid4())})
    assert reply.status_code == 200, reply.text
    assert reply.json()["released_bytes"] == size
    assert not artifact.exists()
    assert client.get(f"/api/collections/{library}/storage").json()["tag_result_bytes"] == 0


def test_prediction_cleanup_preserves_historical_observation(container, client, source, tmp_path, monkeypatch):
    monkeypatch.setattr(container.tags, "enabled", True)
    library = register(client, container, source, "published-target")
    model, _, _ = register_synthetic_tagger(container, tmp_path, label_count=2)
    fingerprint = model["fingerprint"]
    with container.store.write() as tx:
        aid = tx.connection.execute(text("SELECT asset_id FROM assets")).scalar_one()
        manifest = container.taggers.manifest(tx, fingerprint)
        profile = container.tags.create_profile(tx, {
            "tagger_fingerprint": fingerprint,
            "vocabulary_pack_version": "synthetic-v1",
            "policy": {"thresholds": {"general": 0.5}, "enabled_categories": ["general"],
                       "mutual_exclusions": [], "margin": 0},
        }, manifest)
        pid = profile["profile_id"]
        row = container.taggers.prepare_output(container.assets.detail(tx, aid), fingerprint, manifest, [0.2, 0.8])
        container.taggers.save(tx, row)
        container.tags.assignment(tx, pid, aid, "READY", prediction_id=row["prediction_id"])
        tx.connection.execute(text("""
            INSERT INTO tag_raw_observations VALUES('historical',:asset,NULL,:prediction,'1',0.8,
                :fingerprint,'blue','general','MODEL','UNREVIEWED',0,'now')
        """), {"asset": aid, "prediction": row["prediction_id"], "fingerprint": fingerprint})
    preview = client.post(cleanup_url(library, "preview"), json={"kind": "tags"}).json()
    assert preview["retained_results"] == 1 and preview["removable_results"] == 0
    result = client.post(
        cleanup_url(library, "confirm"), json={"kind": "tags", "preview": preview["preview"]},
        headers={"Idempotency-Key": "protected-tag-cleanup"},
    )
    assert result.status_code == 200, result.text
    assert result.json()["released_bytes"] == 0
    assert (container.settings.data_dir / row["output_ref"]).is_file()
    with container.store.read() as tx:
        assignments = container.tags.assignment_records(tx, pid)
        assert assignments[0]["prediction_id"] is None
        assert container.taggers.publication_outputs(tx, profile, assignments) == []
        assert tx.connection.execute(text("SELECT count(*) FROM tag_raw_observations")).scalar_one() == 1


def test_installed_default_storage_follows_installation_and_preserves_legacy(monkeypatch, tmp_path):
    root = tmp_path / "application"
    version = root / "versions" / "test-version"
    version.mkdir(parents=True)
    (version / ".pvi-release").write_text("fixture")
    local = tmp_path / "local"
    monkeypatch.setattr("pvi_core.platform.config.WORKSPACE", version)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert default_data_dir() == root / "library-data"
    legacy_db = local / "PVI/db/pvi.sqlite3"
    legacy_db.parent.mkdir(parents=True)
    legacy_db.touch()
    assert default_data_dir() == local / "PVI"
    config = root / "library-data/config/local.toml"
    config.parent.mkdir(parents=True)
    config.touch()
    assert default_data_dir() == root / "library-data"
