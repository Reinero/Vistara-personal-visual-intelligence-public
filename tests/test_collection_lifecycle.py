"""Two independent operations against the same isolated fixture backup."""

# ruff: noqa: F811

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from uuid import uuid4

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
