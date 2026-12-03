"""Two independent operations against the same isolated fixture backup."""

# ruff: noqa: F811

import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy import text
from test_auto_tags import queue as queue_tags
from test_auto_tags import tagged  # noqa: F401
from test_multi_source_queries_d3 import search
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401

from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.maintenance import backup, restore
from services.worker.main import run_worker

BASE = "/api/collections/lifecycle"


def post(client, path, body, key=None):
    return client.post(path, json=body, headers={"Idempotency-Key": key or str(uuid4())})


def preview(client, selection):
    reply = post(client, BASE + "/preview", selection)
    assert reply.status_code == 200, reply.text
    return reply.json()


def confirm(client, selection, view=None, key=None):
    view = view or preview(client, selection)
    return post(client, BASE + "/confirm", selection | {"preview": view["preview"]}, key)


def add(client, root):
    reply = confirm(client, {"action": "add", "root": str(root)})
    assert reply.status_code == 200, reply.text
    return reply.json()


def catalog(container, statement, **params):
    with container.store.read() as tx:
        return tx.connection.execute(text(statement), params).all()


def scan(container, client, receipt):
    run_worker(container, once=True)
    result = client.get(BASE + "/" + receipt["operation_id"]).json()
    assert result["scan"]["state"] == "SUCCEEDED", result
    return result


def finish_thumbnail_compaction(container, operation):
    job_id = operation["scan"]["checkpoint"]["thumbnail_job_id"]
    with container.store.read() as tx:
        assert container.jobs.get(tx, job_id)["state"] == "QUEUED"
    run_worker(container, once=True)
    with container.store.read() as tx:
        job = container.jobs.get(tx, job_id)
    assert job["state"] == "SUCCEEDED", job
    return job["checkpoint"]


def test_background_removal_waits_for_existing_ingest(container, client, source):
    added = add(client, source)
    library = added["library_id"]
    selection = {"action": "remove", "library_id": library, "background": True}
    view = preview(client, selection)
    assert view["wait_for_tasks"] and not view["blockers"]
    operation = str(uuid4())
    accepted = confirm(client, selection, view, operation)
    assert accepted.status_code == 202, accepted.text
    assert catalog(container, "SELECT retired_at FROM libraries WHERE library_id=:lib", lib=library) == [(None,)]
    assert client.get(BASE + "/" + operation).json()["scan"]["state"] == "QUEUED"
    run_worker(container, once=True)
    run_worker(container, once=True)
    finished = client.get(BASE + "/" + operation).json()
    assert finished["scan"]["error"]["code"] == "COLLECTION_PREVIEW_STALE", finished
    fresh = confirm(client, selection)
    assert fresh.status_code == 202
    for _ in range(4):
        run_worker(container, once=True)
    assert client.get(BASE + "/" + fresh.json()["operation_id"]).json()["scan"]["state"] == "SUCCEEDED"
    assert catalog(container, "SELECT retired_at FROM libraries WHERE library_id=:lib", lib=library)[0][0]
    assert any(source.iterdir())


def test_background_removal_preserves_asset_added_after_confirmation(container, client, source):
    added = add(client, source)
    finish_thumbnail_compaction(container, scan(container, client, added))
    library = added["library_id"]
    selection = {"action": "remove", "library_id": library, "background": True}
    operation = confirm(client, selection).json()["operation_id"]
    Image.new("RGB", (13, 19), "magenta").save(source / "after-confirm.png")
    with container.store.write() as tx:
        container.workflows.queue(tx, library, catalog_only=True)
    run_worker(container, once=True)
    run_worker(container, once=True)
    assert client.get(BASE + "/" + operation).json()["scan"]["error"]["code"] == "COLLECTION_PREVIEW_STALE"
    assert catalog(container, """SELECT a.retired_at FROM asset_files f JOIN assets a USING(asset_id)
                                 WHERE normalized_path LIKE '%after-confirm.png'""") == [(None,)]


def test_waiting_removal_skips_claim_until_dependency_finishes(container, client, source):
    added = add(client, source)
    finish_thumbnail_compaction(container, scan(container, client, added))
    library = added["library_id"]
    with container.store.write() as tx:
        dependency = container.jobs.submit_thumbnail_compaction(tx, {"library_id": library})
    selection = {"action": "remove", "library_id": library, "background": True}
    accepted = confirm(client, selection).json()
    run_worker(container, once=True)
    waiting = client.get(BASE + "/" + accepted["operation_id"]).json()["scan"]
    assert waiting["checkpoint"]["waiting_job_ids"] == [dependency["job_id"]]
    claim = container.jobs.claim("dependency")
    assert claim["job_id"] == dependency["job_id"]
    assert container.jobs.claim("another-worker") is None
    with container.store.write() as tx:
        container.jobs.finish(tx, claim["job_id"], claim["lease_token"], "SUCCEEDED")
    run_worker(container, once=True)
    assert client.get(BASE + "/" + accepted["operation_id"]).json()["scan"]["state"] == "SUCCEEDED"


def snapshots(container):
    return {
        table: catalog(container, "SELECT * FROM " + table + " ORDER BY rowid")
        for table in ("people_scans", "people_faces", "people_index", "people_edits")
    }


def by_file(container):
    return {
        Path(path).name: asset
        for path, asset in catalog(
            container,
            "SELECT normalized_path,asset_id FROM asset_files JOIN libraries USING(library_id) "
            "WHERE libraries.retired_at IS NULL AND status='AVAILABLE'",
        )
    }


def test_collection_retry_preserves_catalog_scan_and_home_view(container, client, source):
    operation = add(client, source)
    failed = operation["job_id"]
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE jobs SET state='FAILED' WHERE job_id=:id"), {"id": failed})
    reply = post(client, BASE + "/" + operation["operation_id"] + "/retry", {"job_id": failed})
    assert reply.status_code == 200, reply.text
    replacement = reply.json()["job_id"]
    assert replacement != failed
    with container.store.read() as tx:
        job = container.jobs.get(tx, replacement)
        assert job["payload"]["catalog_only"] is True
    page = post(client, "/api/browse/home", {"limit": 42})
    assert page.status_code == 200, page.text
    assert page.json()["home_view"]["updating"] is True
    completed = scan(container, client, operation)
    assert completed["job_id"] == replacement


def test_same_backup_remove_and_takeover(container, client, tmp_path, monkeypatch):
    parent, other = tmp_path / "P", tmp_path / "Q"
    a, b = parent / "A", parent / "B"
    for folder in (a, b, other):
        folder.mkdir(parents=True)
    for destination, name, color in (
        (a, "exclusive.png", "red"),
        (a, "shared.png", "blue"),
        (b, "b.png", "olive"),
        (other, "exclusive.png", "teal"),
    ):
        Image.new("RGB", (20, 20), color).save(destination / name)
    shutil.copyfile(a / "shared.png", other / "shared.png")
    registered = {}
    for directory in (a, b, other):
        registered[directory] = scan(container, client, add(client, directory))
    ids = {
        Path(path): asset
        for path, asset in catalog(container, "SELECT normalized_path,asset_id FROM asset_files")
    }
    file_identity = dict(catalog(container, "SELECT normalized_path,file_id FROM asset_files"))
    one, two = ids[a / "exclusive.png"], ids[a / "shared.png"]
    feedback = {}
    for asset in (one, two):
        response = post(
            client, f"/api/assets/{asset}/feedback", {"expected_revision": 0, "rating": 4, "favorite": True}
        )
        assert response.status_code == 200, response.text
        feedback[asset] = response.json()
    with container.store.write() as tx:
        for position, asset in enumerate((one, two)):
            tx.connection.execute(text("INSERT INTO people_scans VALUES(:asset,'fixture')"), {"asset": asset})
            tx.connection.execute(
                text("INSERT INTO people_faces VALUES(:p,:id,:asset,'[1,2,3,4]',x'00',x'00')"),
                {"p": position, "id": asset + "-face", "asset": asset},
            )
        tx.connection.execute(
            text("UPDATE people_index SET distances=:d,tree='[[0,1,0.25,2]]',density='[-1,-1]'"),
            {"d": bytes.fromhex("000000000000803e0000803e00000000")},
        )
        state = {
            "groups": {"saved": {"name": "人工组", "items": [one + "-face", two + "-face"]}},
            "skipped": [],
        }
        tx.connection.execute(
            text("INSERT INTO people_edits VALUES(1,:state,0)"), {"state": json.dumps(state)}
        )
    with container.store.write() as tx:
        tx.connection.execute(text("INSERT INTO people_edits SELECT 2,state,1 FROM people_edits WHERE rev=1"))
    lid = registered[b]["library_id"]
    disabled = post(client, f"/api/libraries/{lid}/disable", {"expected_revision": 1})
    assert disabled.status_code == 200, disabled.text
    Image.new("RGB", (20, 20), "green").save(parent / "new.png")
    hashes = {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (*parent.rglob("*.png"), *other.rglob("*.png"))
    }
    initial = snapshots(container)
    old_people_view = client.get("/api/people").json()
    package = tmp_path / "baseline-package"
    backup(container.store, container.settings.data_dir, package)
    restored = tmp_path / "restored"
    restore(package, restored)

    remove = {"action": "remove", "library_id": registered[a]["library_id"]}
    impact = preview(client, remove)
    assert impact["counts"]["exclusive"] == impact["counts"]["shared"] == 1
    assert impact["counts"]["人物框"] == 1
    assert snapshots(container) == initial
    with container.store.write() as tx:
        pending = container.jobs.submit_people(tx, {"assets": [one]})
    assert preview(client, remove)["blockers"]
    assert confirm(client, remove, impact).status_code == 409
    with container.store.write() as tx:
        container.jobs.cancel(tx, pending["job_id"])
    impact = preview(client, remove)

    def fail_after_retirement(*args):
        raise PVIError("FIXTURE_ABORT", "Transactional rollback fixture", 409)

    with monkeypatch.context() as patch:
        patch.setattr("pvi_core.workflows.collection_lifecycle.remove_observations", fail_after_retirement)
        assert confirm(client, remove, impact).json()["error"]["code"] == "FIXTURE_ABORT"
    assert snapshots(container) == initial
    assert any(
        row["library_id"] == remove["library_id"] for row in client.get("/api/libraries").json()["items"]
    )
    impact = preview(client, remove)
    key = str(uuid4())
    cleared = confirm(client, remove, impact, key)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == confirm(client, remove, impact, key).json()
    assert client.get(BASE + "/" + key).json()["kind"] == "remove"
    assert client.get("/api/assets/" + one).status_code == 404
    assert client.get(f"/api/assets/{one}/feedback").status_code == 404
    assert client.get(f"/api/assets/{two}/feedback").json() == feedback[two]
    assert len(snapshots(container)["people_faces"]) == 1
    people_view = client.get("/api/people").json()
    assert people_view["groups"][0]["items"] == [two + "-face"]
    assert (
        post(
            client, "/api/people/edit", {"action": "undo", "version": old_people_view["version"]}
        ).status_code
        == 409
    )
    assert (
        post(client, "/api/people/edit", {"action": "undo", "version": people_view["version"]}).status_code
        == 200
    )
    assert client.get("/api/people").json()["groups"][0]["items"] == [two + "-face"]
    assert (
        post(
            client, "/api/libraries/" + remove["library_id"] + "/enable", {"expected_revision": 2}
        ).status_code
        == 409
    )
    again = scan(container, client, add(client, a))
    assert again["library_id"] != remove["library_id"]
    assert (
        catalog(
            container,
            "SELECT asset_id FROM asset_files WHERE library_id=:i AND normalized_path=:p",
            i=again["library_id"],
            p=str(a / "exclusive.png").lower(),
        )[0][0]
        != one
    )
    assert by_file(container)["shared.png"] == two
    assert not catalog(container, "PRAGMA foreign_key_check")
    assert all(hashlib.sha256(path.read_bytes()).hexdigest() == digest for path, digest in hashes.items())

    container.store.engine.dispose()
    with (
        sqlite3.connect(restored / "db/pvi.sqlite3") as source,
        sqlite3.connect(container.store.path) as destination,
    ):
        source.backup(destination)
    assert snapshots(container) == initial
    take = {"action": "add", "root": str(parent)}
    impact = preview(client, take)
    assert impact["kind"] == "takeover"
    assert {r["enabled"] for r in impact["libraries"]} == {0, 1}
    reply = confirm(client, take, impact)
    assert reply.status_code == 200, reply.text
    operation = reply.json()
    offline = parent.with_name("offline-P")
    parent.rename(offline)
    run_worker(container, once=True)
    receipt_url = BASE + "/" + operation["operation_id"]
    failed = client.get(receipt_url).json()
    assert failed["scan"]["state"] == "FAILED"
    assert snapshots(container) == initial
    offline.rename(parent)
    retry = post(client, receipt_url + "/retry", {"job_id": failed["job_id"]})
    assert retry.status_code == 200, retry.text
    assert retry.json()["job_id"] != failed["job_id"]
    scan(container, client, retry.json())
    assert snapshots(container) == initial
    after = dict(catalog(container, "SELECT normalized_path,file_id FROM asset_files"))
    assert all(after[path] == identity for path, identity in file_identity.items())
    assert by_file(container)["shared.png"] == two
    for asset in (one, two):
        assert client.get(f"/api/assets/{asset}/feedback").json() == feedback[asset]
    assert (
        catalog(
            container, "SELECT count(*) FROM jobs WHERE kind LIKE 'workflows.tags.%' OR kind='people.scan'"
        )[0][0]
        == 0
    )
    assert all(hashlib.sha256(path.read_bytes()).hexdigest() == digest for path, digest in hashes.items())
    assert len(client.get("/api/libraries").json()["items"]) == 2

    moved = b / "renamed.png"
    (a / "exclusive.png").rename(moved)
    Image.new("RGB", (20, 20), "black").save(a / "exclusive.png")
    rescan = confirm(client, {"action": "rescan", "library_id": operation["library_id"]})
    assert rescan.status_code == 200, rescan.text
    scan(container, client, rescan.json())
    active = {
        Path(path): asset
        for path, asset in catalog(
            container,
            "SELECT normalized_path,asset_id FROM asset_files WHERE library_id=:i AND status='AVAILABLE'",
            i=operation["library_id"],
        )
    }
    assert active[moved] == one
    assert active[a / "exclusive.png"] != one
    assert hashlib.sha256(moved.read_bytes()).hexdigest() == hashes[a / "exclusive.png"]
    assert not catalog(container, "PRAGMA foreign_key_check")


def test_published_predictions_survive_takeover_and_shared_reregistration(dual, tmp_path):
    container, client, *_ = dual
    predict(dual)
    activate(dual)
    with container.store.read() as tx:
        old = container.assets.libraries(tx)[0]
    source = Path(old["root"])
    shared = tmp_path / "outside" / "shared"
    shared.mkdir(parents=True)
    shutil.copyfile(source / "one.png", shared / "one.png")
    shared_id = scan(container, client, add(client, shared))["library_id"]
    before = catalog(
        container, "SELECT asset_id,prediction_id FROM tag_prediction_artifacts ORDER BY prediction_id"
    )

    def hits():
        results = search(client)
        suggestions = client.get("/api/browse/tag-index", params={
            "projection_id": results["projection_version"], "source": "any", "q": "test_shape"
        })
        assert suggestions.status_code == 200, suggestions.text
        count = sum(row["count"] for row in suggestions.json()["items"] if row["raw_tag"] == "test_shape")
        assert count == len(results["items"])
        return [
            (row["asset_id"], row["matched_evidence"], row["match_explanation"])
            for row in results["items"]
        ]

    original_hits = hits()
    assert len(original_hits) == 4
    # The existing project root also holds model resources, so move only the
    # registered directory into a dedicated parent using the recovery owner.
    parent = tmp_path / "parent"
    parent.mkdir()
    child = parent / "child"
    child.mkdir()
    for raw in source.glob("*.png"):
        shutil.copyfile(raw, child / raw.name)
    with container.store.read() as tx:
        snapshot = container.assets.path_recovery_snapshot(tx, old["library_id"])
    with container.assets.verify_root_mapping(snapshot, str(child)) as verified:
        with container.store.write() as tx:
            container.assets.relocate_root(tx, snapshot, verified)
    takeover = add(client, parent)
    scan(container, client, takeover)
    assert hits() == original_hits
    assert (
        catalog(
            container, "SELECT asset_id,prediction_id FROM tag_prediction_artifacts ORDER BY prediction_id"
        )
        == before
    )
    removal = confirm(client, {"action": "remove", "library_id": takeover["library_id"]})
    assert removal.status_code == 200, removal.text
    assert removal.json()["counts"]["shared"] == 1
    assert removal.json()["counts"]["exclusive"] == 3
    drain(container)
    resolution = client.get(BASE + "/" + removal.json()["operation_id"]).json()
    assert resolution["projection"]["state"] == "SUCCEEDED", resolution
    shared_hits = hits()
    assert len(shared_hits) == 1
    scan(container, client, add(client, parent))
    assert hits() == shared_hits
    assert client.get("/api/libraries").json()["items"][0]["library_id"] == shared_id
    for asset, sha in catalog(container, "SELECT asset_id,sha256 FROM assets WHERE retired_at IS NOT NULL"):
        for (fingerprint,) in catalog(
            container, "SELECT DISTINCT fingerprint FROM tag_prediction_artifacts WHERE asset_id=:a", a=asset
        ):
            with container.store.read() as tx:
                assert container.taggers.cached(tx, sha, fingerprint) is None
    assert not catalog(container, "PRAGMA foreign_key_check")
    profile = dual[2][0]
    old_asset, retired_sha = catalog(
        container, "SELECT asset_id,sha256 FROM assets WHERE retired_at IS NOT NULL ORDER BY asset_id LIMIT 1"
    )[0]
    current_asset = catalog(
        container, "SELECT asset_id FROM assets WHERE sha256=:s AND retired_at IS NULL", s=retired_sha
    )[0][0]
    queue_tags((container, client, profile, current_asset))
    drain(container)
    new_prediction = catalog(
        container, "SELECT prediction_id FROM tag_prediction_artifacts WHERE asset_id=:a", a=current_asset
    )[0][0]
    assert old_asset != current_asset
    assert new_prediction not in {row.prediction_id for row in before}
    assert not catalog(container, "PRAGMA foreign_key_check")


def test_remove_preview_blocks_protected_visual_reference(container, client, source):
    operation = scan(container, client, add(client, source))
    with container.store.write() as tx:
        tx.connection.execute(
            text("INSERT INTO embeddings SELECT asset_id,'fixture',1,'unused','unused','fixture' FROM assets")
        )
    selection = {"action": "remove", "library_id": operation["library_id"]}
    impact = preview(client, selection)
    assert any("受保护的视觉索引" in reason for reason in impact["blockers"])
    assert confirm(client, selection, impact).status_code == 409
    assert len(client.get("/api/libraries").json()["items"]) == 1
    assert not catalog(container, "SELECT asset_id FROM assets WHERE retired_at IS NOT NULL")


def test_remove_previously_disabled_collection(container, client, source):
    operation = scan(container, client, add(client, source))
    library = operation["library_id"]
    disabled = post(client, f"/api/libraries/{library}/disable", {"expected_revision": 1})
    assert disabled.status_code == 200, disabled.text
    selection = {"action": "remove", "library_id": library}
    impact = preview(client, selection)
    assert impact["libraries"][0]["enabled"] == 0
    assert not impact["blockers"]
    reply = confirm(client, selection, impact)
    assert reply.status_code == 200, reply.text
    assert not client.get("/api/libraries").json()["items"]
    assert (source / "blue.png").is_file()
    assert add(client, source)["library_id"] != library


@pytest.mark.skipif(os.name != "nt", reason="Win32 reader denies delete sharing")
def test_catalog_compaction_preserves_published_thumbnail_when_png_is_open(container, client, tmp_path):
    from pvi_core.platform.adapters.prediction_maintenance import compact_thumbnails

    root = tmp_path / "shared-reader"
    root.mkdir()
    original = root / "solid.png"
    Image.new("RGB", (512, 512), "blue").save(original)
    info = container.assets.inspect(original, root, warm_display=False, defer_thumbnail=True)
    thumbnails = container.settings.data_dir / "thumbnails"
    old_png = thumbnails / info.thumbnail_ref
    receipt = add(client, root)

    with old_png.open("rb") as reader:
        result = scan(container, client, receipt)
        checkpoint = finish_thumbnail_compaction(container, result)
        assert checkpoint["converted"] == 1
        assert checkpoint["cleanup_pending"] == 1
        assert reader.read(8) == bytes.fromhex("89504e470d0a1a0a")
        asset_id, ref = catalog(container, "SELECT asset_id,thumbnail_ref FROM assets")[0]
        assert ref.endswith(".webp")
        with Image.open(thumbnails / ref) as converted, Image.open(old_png) as original_thumb:
            assert converted.convert("RGBA").tobytes() == original_thumb.convert("RGBA").tobytes()
        assert client.get("/api/assets/" + asset_id + "/thumbnail").status_code == 200

    cleanup = compact_thumbnails(container.store, container.settings.data_dir, job_id=receipt["job_id"])
    assert cleanup["converted"] == cleanup["cleanup_pending"] == 0
    assert not old_png.exists()
    assert (thumbnails / ref).is_file()


def test_rescan_reuses_compacted_thumbnail_only_when_source_hash_matches(container, client, tmp_path, monkeypatch):
    root = tmp_path / "rescan-compact"
    root.mkdir()
    original = root / "image.png"
    def write_same_length(color):
        Image.new("RGB", (512, 512), color).save(original)
        original.write_bytes(original.read_bytes().ljust(2048, b"\0"))

    write_same_length("blue")
    receipt = add(client, root)
    finish_thumbnail_compaction(container, scan(container, client, receipt))
    original_stat = original.stat()
    asset, ref = catalog(container, "SELECT asset_id,thumbnail_ref FROM assets")[0]
    assert ref.endswith(".webp")

    inspected = []
    inspect_bytes = container.assets.files.inspect_bytes

    def track_decode(*args, **kwargs):
        inspected.append(True)
        return inspect_bytes(*args, **kwargs)

    monkeypatch.setattr(container.assets.files, "inspect_bytes", track_decode)
    selection = {"action": "rescan", "library_id": receipt["library_id"]}
    unchanged = scan(container, client, confirm(client, selection).json())
    assert unchanged["scan"]["checkpoint"]["thumbnail_candidates"] == 0
    assert "thumbnail_job_id" not in unchanged["scan"]["checkpoint"]
    assert not inspected
    assert by_file(container)["image.png"] == asset

    write_same_length("red")
    os.utime(original, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    assert original.stat().st_size == original_stat.st_size
    replacement = scan(container, client, confirm(client, selection).json())
    assert finish_thumbnail_compaction(container, replacement)["converted"] == 1
    assert inspected == [True]
    assert by_file(container)["image.png"] != asset


def test_rescan_validates_png_and_repairs_corrupt_preview_thumbnail(container, client, source, monkeypatch):
    receipt = add(client, source)
    scan(container, client, receipt)
    asset, current = catalog(container, "SELECT asset_id,thumbnail_ref FROM assets")[0]
    folder = container.settings.data_dir / "thumbnails"
    old = folder / current
    png = old.with_suffix(".png")
    with Image.open(old) as image:
        image.load()
        image.save(png)
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE assets SET thumbnail_ref=:ref WHERE asset_id=:asset"),
                              {"ref": png.relative_to(folder).as_posix(), "asset": asset})
    from pvi_core.platform.adapters import prediction_maintenance

    monkeypatch.setattr(prediction_maintenance, "compact_thumbnails", lambda *a, **k: {
        "converted": 0, "cleanup_pending": 0,
    })
    inspected = []
    inspect = container.assets.files.inspect_bytes

    def observed(*args, **kwargs):
        inspected.append(True)
        return inspect(*args, **kwargs)

    monkeypatch.setattr(container.assets.files, "inspect_bytes", observed)
    rescan = {"action": "rescan", "library_id": receipt["library_id"]}
    before = png.read_bytes()
    scan(container, client, confirm(client, rescan).json())
    assert inspected == []
    assert png.read_bytes() == before
    png.write_bytes(b"corrupt")
    scan(container, client, confirm(client, rescan).json())
    assert inspected == [True]
    with Image.open(png) as image:
        image.load()
    png.unlink()
    scan(container, client, confirm(client, rescan).json())
    assert inspected == [True, True]
    assert png.is_file()
    assert by_file(container)["blue.png"] == asset


def test_browser_thumbnail_checks_session_and_current_visibility(container, client, source):
    from fastapi.testclient import TestClient

    from services.api.app import create_app

    receipt = add(client, source)
    scan(container, client, receipt)
    aid = by_file(container)["blue.png"]
    origin = f"http://127.0.0.1:{container.settings.api.port}"
    with TestClient(create_app(container, "test-local-token"), base_url=origin) as browser:
        media = f"/media/{aid}/thumbnail"
        assert browser.get(media).status_code == 401
        issued = browser.post("/api/runtime/ui-ticket", headers={"Authorization": "Bearer test-local-token"},
                              json={"epoch": container.store.epoch()})
        assert issued.status_code == 201
        assert browser.post(
            "/ui-session", headers={"Authorization": "Bearer " + issued.json()["ticket"], "Origin": origin}
        ).status_code == 204
        thumbnail = browser.get(media)
        assert thumbnail.status_code == 200
        assert thumbnail.headers["Cache-Control"] == "no-store"
        assert thumbnail.headers["Content-Type"] in {"image/png", "image/webp"}
        with container.store.write() as tx:
            tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:a"), {"a": aid})
        assert browser.get(media).status_code == 404


@pytest.mark.parametrize("legacy_keys", [False, True])
def test_retry_only_opens_failed_originals(container, client, tmp_path, monkeypatch, legacy_keys):
    root = tmp_path / "retry"
    root.mkdir()
    for filename, color in (("ok.png", "blue"), ("retry.png", "red")):
        Image.new("RGB", (64, 64), color).save(root / filename)
    (root / "skip.txt").write_text("skip", encoding="utf-8")
    receipt = add(client, root)
    if legacy_keys:
        with container.store.write() as tx:
            payload = container.jobs.get(tx, receipt["job_id"])["payload"]
            payload.pop("scan_path_keys")
            tx.connection.execute(text("UPDATE jobs SET payload_json=:p WHERE job_id=:j"),
                                  {"p": json.dumps(payload), "j": receipt["job_id"]})

    real_inspect = container.assets.inspect
    calls = []
    fail = True

    def inspect(path, *args, **kwargs):
        calls.append(path.name)
        if fail and path.name == "retry.png":
            raise PVIError("PIXEL_LIMIT_EXCEEDED", "test limit", 422)
        return real_inspect(path, *args, **kwargs)

    monkeypatch.setattr(container.assets, "inspect", inspect)
    run_worker(container, once=True)
    before = catalog(container, "SELECT normalized_path,asset_id,revision,last_seen_scan FROM asset_files "
                                    "WHERE status='AVAILABLE'")
    assert len(before) == 1
    fail = False
    calls.clear()
    if not legacy_keys:
        def forbidden(*args):
            pytest.fail("completed retry with stored paths walked the directory")
        monkeypatch.setattr(container.assets, "walk", forbidden)
    result = post(client, BASE + "/" + receipt["operation_id"] + "/retry", {"job_id": receipt["job_id"]})
    assert result.status_code == 200, result.text
    verified = scan(container, client, receipt)["scan"]["checkpoint"]
    assert calls == ["retry.png"]
    assert (verified["processed"], verified["succeeded"], verified["failed"], verified["skipped"]) == (3, 2, 0, 1)
    assert (verified["retry_reused"], verified["retry_attempted"]) == (2, 1)
    assert before[0] in catalog(container, "SELECT normalized_path,asset_id,revision,last_seen_scan "
                                           "FROM asset_files WHERE status='AVAILABLE'")


def test_missing_failed_file_does_not_offer_retry_until_restored(container, client, tmp_path):
    root = tmp_path / "missing-retry"
    root.mkdir()
    path = root / "recover.png"
    path.write_bytes(b"invalid png")
    receipt = add(client, root)
    run_worker(container, once=True)
    path.unlink()
    assert client.get("/api/runtime/activity").json()["retryable"] == []
    assert client.get(BASE + "/" + receipt["operation_id"]).json()["scan"]["retryable_count"] == 0
    endpoint = BASE + "/" + receipt["operation_id"] + "/retry"
    assert post(client, endpoint, {"job_id": receipt["job_id"]}).status_code == 409
    Image.new("RGB", (10, 10), "blue").save(path)
    assert client.get("/api/runtime/activity").json()["retryable"][0]["retryable_count"] == 1
    assert post(client, endpoint, {"job_id": receipt["job_id"]}).status_code == 200
    assert scan(container, client, receipt)["scan"]["checkpoint"]["retry_attempted"] == 1


def test_interrupted_retry_skips_completed_and_finishes_unprocessed_files(container, client, tmp_path, monkeypatch):
    root = tmp_path / "interrupted"
    root.mkdir()
    for filename, color in (("done.png", "red"), ("failed.png", "green"), ("pending.png", "blue")):
        Image.new("RGB", (48, 32), color).save(root / filename)
    receipt = add(client, root)
    parent = container.jobs.claim("interrupted")
    identity, token = parent["job_id"], parent["lease_token"]
    info = container.assets.inspect(root / "done.png", root, warm_display=False, defer_thumbnail=True)
    with container.store.write() as tx:
        asset = container.assets.record(tx, parent["library_id"], root / "done.png", info, token)
        container.jobs.item(tx, identity, token, "SCANPATH:done.png", "SUCCEEDED", asset_id=asset)
        container.jobs.item(tx, identity, token, "SCANPATH:failed.png", "FAILED", "IMAGE_DECODE_FAILED")
        container.jobs.checkpoint(tx, identity, token,
                                  {"total": 3, "processed": 2, "succeeded": 1, "failed": 1, "skipped": 0})
        container.jobs.finish(tx, identity, token, "CANCELLED")

    inspect = container.assets.inspect
    visited = []
    def watch(path, *args, **kwargs):
        visited.append(path.name)
        return inspect(path, *args, **kwargs)

    monkeypatch.setattr(container.assets, "inspect", watch)
    retry = post(client, BASE + "/" + receipt["operation_id"] + "/retry", {"job_id": identity})
    assert retry.status_code == 200
    checkpoint = scan(container, client, receipt)["scan"]["checkpoint"]
    assert sorted(visited) == ["failed.png", "pending.png"]
    assert (checkpoint["retry_reused"], checkpoint["retry_attempted"], checkpoint["succeeded"]) == (1, 2, 3)
    assert catalog(container, "SELECT status FROM asset_files WHERE asset_id=:id", id=asset) == [("AVAILABLE",)]


def test_collection_preview_cleanup_keeps_shared_originals_and_thumbnail(container, client, tmp_path):
    left = tmp_path / "left"
    right = tmp_path / "right"
    for root in (left, right):
        root.mkdir()
    exclusive = left / "exclusive.png"
    shared = left / "shared.png"
    Image.new("RGB", (64, 48), "orange").save(exclusive)
    Image.new("RGB", (64, 48), "purple").save(shared)
    shutil.copyfile(shared, right / "shared.png")
    collection = scan(container, client, add(client, left))["library_id"]
    scan(container, client, add(client, right))
    left_sha, duplicate_sha = (hashlib.sha256(path.read_bytes()).hexdigest() for path in (exclusive, shared))
    for path, sha in ((exclusive, left_sha), (shared, duplicate_sha)):
        for variant in ("fit1600", "fit2560"):
            container.assets.generate_rendition(path.read_bytes(), sha, variant, lambda: None)
    root = f"/api/collections/{collection}/storage"
    stored = client.get(root).json()
    preview = client.post(root + "/cleanup/preview", json={"kind": "previews"}).json()
    assert preview["preview_entries"] == 2 and preview["shared_assets"] == 1
    assert 0 < preview["preview_bytes"] < stored["preview_bytes"]
    body = {"kind": "previews", "preview": preview["preview"]}
    response = client.post(root + "/cleanup/confirm", json=body, headers={"Idempotency-Key": "preview-clean"})
    assert response.status_code == 200, response.text
    cleared = response.json()
    assert cleared["released_bytes"] == preview["preview_bytes"]
    after = client.get(root).json()
    assert after == stored | {"preview_bytes": stored["preview_bytes"] - cleared["released_bytes"]}
    assert exclusive.is_file() and shared.is_file()
    assert not container.assets.files.renditions.cache_pairs({left_sha})
    assert len(container.assets.files.renditions.cache_pairs({duplicate_sha})) == 2
    rebuilt = container.assets.generate_rendition(exclusive.read_bytes(), left_sha, "fit1600", lambda: None)
    assert rebuilt["state"] == "READY"
    duplicate = client.post(root + "/cleanup/confirm", json=body, headers={"Idempotency-Key": "preview-clean"})
    assert duplicate.json() == cleared
    assert container.assets.rendition_metadata(left_sha, "fit1600")["state"] == "READY"
    stale = client.post(root + "/cleanup/confirm", json=body, headers={"Idempotency-Key": "stale-clean"})
    assert stale.status_code == 409
