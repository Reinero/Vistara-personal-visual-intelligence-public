from array import array
from pathlib import Path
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


def test_cleanup_compacts_published_loose_files_and_allows_same_selection_rescan(tmp_path, monkeypatch):
    from hashlib import sha256

    from fastapi.testclient import TestClient
    from test_annotations_api import post
    from test_tag_projection import query

    from pvi_core.bootstrap.container import build, maintenance
    from pvi_core.platform.config import Settings
    from pvi_core.vision.prediction_storage import read_frame
    from services.api.app import create_app

    class Model:
        def __init__(self, manifest):
            self.size = manifest["output_dimension"]

        def predict(self, raw):
            return [0.2, 0.9] + [0.123456789] * (self.size - 2)

    source = tmp_path / "images"
    other = tmp_path / "shared"
    source.mkdir()
    other.mkdir()
    shared = source / "shared.png"
    sole = source / "sole.png"
    Image.new("RGB", (80, 60), "blue").save(shared)
    Image.new("RGB", (80, 60), "red").save(sole)
    (other / "shared.png").write_bytes(shared.read_bytes())
    data = tmp_path / "library"
    c = build(Settings(data_dir=data, modules={"taxonomy": True, "vision_tagger": True}),
              initialize=True, tagger_factory=Model)
    try:
        with TestClient(create_app(c, "isolated")) as api:
            api.headers["Authorization"] = "Bearer isolated"
            library = register(api, c, source, "legacy-predictions")
            register(api, c, other, "shared-fixture")
            model, *_ = register_synthetic_tagger(c, tmp_path, label_count=1200)
            profile = post(api, "/api/tags/prediction-profiles", {
                "tagger_fingerprint": model["fingerprint"],
                "vocabulary_pack_version": "synthetic-v1",
                "policy": {"thresholds": {"general": 0.5}, "enabled_categories": ["general"],
                           "mutual_exclusions": [], "margin": 0},
            }, status=201)
            pid = profile["profile_id"]
            with c.store.read() as tx:
                ids = [row[0] for row in tx.connection.execute(text("SELECT asset_id FROM assets ORDER BY asset_id"))]

            def selection():
                return api.post("/api/tags/predictions/preview-selection", json={
                    "asset_ids": ids, "profile_id": pid, "include_hidden": False,
                }).json()

            def scan_labels(key):
                chosen = selection()
                run = post(api, "/api/tags/prediction-runs", {
                    "selection_id": chosen["selection_id"], "profile_id": pid,
                    "expected_catalog_revision": chosen["catalog_revision"],
                }, key=key, status=202)
                run_worker(c, once=True)
                assert api.get(f"/api/tags/prediction-runs/{run['run_id']}").json()["state"] == "SUCCEEDED"
                return run

            with monkeypatch.context() as old:
                old.setattr("pvi_core.vision.tagging.encode_output", lambda raw: (raw, ".json"))
                before = scan_labels("old-format")
            post(api, f"/api/tags/prediction-profiles/{pid}/activate", {
                "selection_id": selection()["selection_id"], "expected_activation_revision": 0,
                "confirm_partial": False,
            }, status=202)
            run_worker(c, once=True)
            assert query(api, "raw_tag:test_shape")["count"] == 2
            with c.store.read() as tx:
                old = c.taggers.cached(tx, sha256(sole.read_bytes()).hexdigest(), model["fingerprint"])
                shared_row = c.taggers.cached(tx, sha256(shared.read_bytes()).hexdigest(), model["fingerprint"])
            raw = (data / old["output_ref"]).read_bytes()
            assert len(raw) > 8192 and old["output_ref"].endswith(".json")

            preview = api.post(cleanup_url(library, "preview"), json={"kind": "tags"}).json()
            assert preview["legacy_files"] == 1 and preview["legacy_bytes"] == len(raw)
            assert preview["shared_assets"] == 1 and preview["retained_results"] == 1
            body = {"kind": "tags", "preview": preview["preview"]}
            result = post(api, cleanup_url(library, "confirm"), body, key="compressed-cleanup")
            frame = data / (old["output_ref"] + ".zst")
            assert result["compacted_files"] == 1
            assert result["released_bytes"] == len(raw) - frame.stat().st_size > 0
            assert result["pending_reclaim_bytes"] == 0
            assert not (data / old["output_ref"]).exists()
            assert (data / shared_row["output_ref"]).is_file()
            assert read_frame(frame, old["checksum"]) == raw
            assert c.taggers.output(old)["scores"][1] == 0.9  # A read already holding the old filename.
            assert post(api, cleanup_url(library, "confirm"), body, key="compressed-cleanup") == result
            run_worker(c, once=True)
            assert query(api, "raw_tag:test_shape")["count"] == 1
            backup = tmp_path / "backed-up"
            maintenance().backup(c.store, data, backup)
            maintenance().restore(backup, tmp_path / "restored")
            assert (tmp_path / "restored" / frame.relative_to(data)).is_file()

            after = scan_labels("same-selection-after-cleanup")
            assert after["run_id"] != before["run_id"]
            assert query(api, "raw_tag:test_shape")["count"] == 2
            assert not (data / old["output_ref"]).exists()
            assert sole.is_file() and shared.is_file()
    finally:
        c.store.engine.dispose()



def test_missing_cleanup_rechecks_originals_preserves_shared_and_logs_reclaimed_space(
    container, client, source, tmp_path
):
    deleted = source / "deleted.png"
    Image.new("RGB", (80, 60), "red").save(deleted)
    original = deleted.read_bytes()
    shared = source / "blue.png"
    other = tmp_path / "other-copy"
    other.mkdir()
    (other / shared.name).write_bytes(shared.read_bytes())
    library = register(client, container, source, "missing-target")
    register(client, container, other, "missing-other")
    run_worker(container, once=True)
    with container.store.read() as tx:
        db = tx.connection
        rows = {Path(p).name: (asset, sha, ref) for p, asset, sha, ref in db.execute(text("""
            SELECT f.normalized_path,a.asset_id,a.sha256,a.thumbnail_ref FROM asset_files f
            JOIN assets a USING(asset_id) WHERE f.library_id=:id
        """), {"id": library})}
    removed_asset, digest, ref = rows[deleted.name]
    cache = container.assets.files.renditions
    cache.generate(original, digest, "fit1600", lambda: None)
    thumb = container.settings.data_dir / "thumbnails" / ref
    shared_thumb = container.settings.data_dir / "thumbnails" / rows[shared.name][2]
    pairs = cache.cache_pairs({digest})
    assert len(pairs) == 1
    cache_files = [cache.root / name for name in pairs[0][1:3]]
    expected = sum(p.stat().st_size for p in [thumb, *cache_files])

    def preview():
        response = client.post(cleanup_url(library, "preview"), json={"kind": "missing"})
        assert response.status_code == 200, response.text
        return response.json()

    def confirm(plan, key):
        return client.post(cleanup_url(library, "confirm"), json={"kind": "missing", "preview": plan["preview"]},
                           headers={"Idempotency-Key": key})

    deleted.unlink()
    shared.unlink()
    plan = preview()
    assert (plan["missing_files"], plan["retired_assets"], plan["shared_assets"]) == (2, 1, 1)
    assert plan["cache_files"] == 3 and plan["cache_bytes"] == expected
    assert thumb.is_file()
    deleted.write_bytes(original)
    assert confirm(plan, "restored").status_code == 409
    assert thumb.is_file()

    deleted.unlink()
    done = confirm(preview(), "confirmed")
    assert done.status_code == 200, done.text
    result = done.json()
    assert result["missing_files"] == 2 and result["removed_cache_files"] == 3
    assert result["released_bytes"] == expected and not result["pending_cache_files"]
    assert not any(p.exists() for p in [thumb, *cache_files])
    assert shared_thumb.is_file() and (other / shared.name).is_file()
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT retired_at FROM assets WHERE asset_id=:id"),
                                     {"id": removed_asset}).scalar_one()
        assert not tx.connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    again = preview()
    assert not again["missing_files"] and not again["cache_files"]
    events = client.get("/api/system/logs", params={"module": "library", "q": "清理缺失图片"}).json()["items"]
    assert len(events) == 1
    assert events[0]["collection"] == "missing-target" and events[0]["released_bytes"] == expected
    assert [item["value"] for item in events[0]["counts"]] == [2, 3]

    source.rename(tmp_path / "offline")
    offline = client.post(cleanup_url(library, "preview"), json={"kind": "missing"})
    assert offline.status_code == 409


def test_missing_cleanup_retries_locked_cache_without_double_counting(container, client, source, monkeypatch):
    library = register(client, container, source, "locked-missing")
    run_worker(container, once=True)
    with container.store.read() as tx:
        ref = tx.connection.execute(text("SELECT thumbnail_ref FROM assets")).scalar_one()
    thumb = container.settings.data_dir / "thumbnails" / ref
    size = thumb.stat().st_size
    (source / "blue.png").unlink()
    unlink = Path.unlink
    with monkeypatch.context() as patch:
        def locked(path, *args, **kwargs):
            if path == thumb:
                raise PermissionError(path)
            return unlink(path, *args, **kwargs)
        patch.setattr(Path, "unlink", locked)
        plan = client.post(cleanup_url(library, "preview"), json={"kind": "missing"}).json()
        body = {"kind": "missing", "preview": plan["preview"]}
        headers = {"Idempotency-Key": "locked"}
        reply = client.post(cleanup_url(library, "confirm"), json=body, headers=headers)
        assert reply.status_code == 200, reply.text
        assert reply.json()["pending_cache_files"] == 1 and reply.json()["released_bytes"] == 0
    assert client.post(cleanup_url(library, "confirm"), json=body, headers=headers).json() == reply.json()
    plan = client.post(cleanup_url(library, "preview"), json={"kind": "missing"}).json()
    assert plan["missing_files"] == 0 and plan["cache_files"] == 1
    retry = client.post(cleanup_url(library, "confirm"), json={"kind": "missing", "preview": plan["preview"]},
                        headers={"Idempotency-Key": "unlocked"})
    assert retry.status_code == 200, retry.text
    assert retry.json()["released_bytes"] == size and retry.json()["pending_cache_files"] == 0
    assert not thumb.exists()



def test_all_collection_cleanup_deduplicates_shared_assets(container, client, source, tmp_path):
    copy = tmp_path / "bulk-shared"
    copy.mkdir()
    first, second = source / "blue.png", copy / "blue.png"
    raw = first.read_bytes()
    second.write_bytes(raw)
    library = register(client, container, source, "bulk-a")
    register(client, container, copy, "bulk-b")
    run_worker(container, once=True)
    with container.store.write() as tx:
        asset, sha = tx.connection.execute(text("SELECT asset_id,sha256 FROM assets")).one()
        tx.connection.execute(text("INSERT INTO people_scans VALUES(:a,'fixture')"), {"a": asset})
    cache = container.assets.files.renditions
    cache.generate(raw, sha, "fit1600", lambda: None)

    def preview(kind):
        response = client.post(cleanup_url("all", "preview"), json={"kind": kind})
        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan["collection_count"] == 2
        return plan

    def confirm(kind, plan=None):
        plan = plan or preview(kind)
        response = client.post(cleanup_url("all", "confirm"), json={"kind": kind, "preview": plan["preview"]},
                               headers={"Idempotency-Key": "bulk-" + kind})
        assert response.status_code == 200, response.text
        return response.json()

    assert client.post(cleanup_url(library, "preview"), json={"kind": "previews"}).json()["preview_entries"] == 0
    prior = preview("previews")
    assert prior["preview_entries"] == 1 and prior["shared_assets"] == 0
    assert client.post(cleanup_url(library, "confirm"),
                       json={"kind": "previews", "preview": prior["preview"]},
                       headers={"Idempotency-Key": "wrong-bulk-scope"}).status_code == 409
    assert confirm("previews", prior)["released_bytes"] == prior["preview_bytes"] > 0
    assert confirm("people")["scanned_assets"] == 1
    assert first.is_file() and second.is_file()
    first.unlink()
    assert preview("missing")["retired_assets"] == 0
    second.unlink()
    reply = confirm("missing")
    assert reply["missing_files"] == 2 and reply["retired_assets"] == 1 and reply["removed_cache_files"] == 1
    assert preview("missing")["missing_files"] == 0
