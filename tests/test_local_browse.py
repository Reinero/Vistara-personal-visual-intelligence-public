import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import text
from test_annotations_api import post

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError
from services.worker.main import run_worker


def setup(c, api, source):
    lib = post(api, "/api/libraries", {"root": str(source), "display_name": "synthetic"}, status=201)
    with c.store.write() as tx:
        c.workflows.queue(tx, lib["library_id"], True)
    run_worker(c, once=True)
    return lib


def browse(api, **body):
    r = api.post("/api/browse/assets", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_gallery_three_sort_keys_grouping_and_navigation(container, client, source):
    import os
    from datetime import datetime

    fixtures = [
        ("alpha/a-old.png", "PNG", 1, "2025-02-01"),
        ("alpha/z-new.png", "PNG", 2, "2026-03-02"),
        ("alpha/b.jpg", "JPEG", 3, "2025-02-02"),
        ("zeta/a.png", "PNG", 4, "2026-03-04"),
    ]
    for relative, format_, color, date in fixtures:
        target = source / relative
        target.parent.mkdir(exist_ok=True)
        Image.new("RGB", (20, 20), (color * 31, 51, 81)).save(target, format_)
        stamp = datetime.fromisoformat(date + "T12:00:00").timestamp()
        os.utime(target, (stamp, stamp))
    lib = setup(container, client, source)
    filters = {"library_ids": [lib["library_id"]], "directory": "alpha",
               "sort_keys": ["path_asc", "format_desc", "modified_desc"], "group_by": "path"}
    reply = browse(client, **filters, limit=2)
    rows = reply["items"] + browse(client, **filters, cursor=reply["next_cursor"], limit=2)["items"]
    assert [row["display_name"] for row in rows] == ["z-new.png", "a-old.png", "b.jpg"]
    assert len({row["group_key"] for row in rows}) == 1
    assert rows[0]["group_label"].endswith("/alpha")
    reverse = browse(client, **(filters | {"sort_keys": ["path_asc", "format_desc", "modified_asc"]}))
    assert [row["display_name"] for row in reverse["items"]] == ["a-old.png", "z-new.png", "b.jpg"]
    for grouping, expected in [
        ("format", ["PNG", "PNG", "JPEG"]),
        ("week", ["2026-03-02", "2025-01-27", "2025-01-27"]),
        ("month", ["2026-03", "2025-02", "2025-02"]),
        ("year", ["2026", "2025", "2025"]),
        ("people", [None, None, None]),
    ]:
        overrides = filters | {"group_by": grouping}
        assert [row["group_key"] for row in browse(client, **overrides)["items"]] == expected
    around = client.post("/api/browse/navigation/adjacent", json={
        "version": 1, "action": "OPEN", "origin": {"kind": "CATALOG", "filters": filters},
        "current_asset_id": rows[1]["asset_id"],
    })
    assert around.status_code == 200, around.text
    assert around.json()["filmstrip"] == [item["asset_id"] for item in rows]
    invalid = client.post("/api/browse/assets", json={"sort_keys": ["name_asc", "name_desc"]})
    assert invalid.status_code == 422


def test_catalog_directory_query_never_walks_and_same_file_binding(container, client, source, monkeypatch):
    (source / "other").mkdir()
    (source / "other" / "duplicate.png").write_bytes((source / "blue.png").read_bytes())
    lib = setup(container, client, source)
    monkeypatch.setattr(container.assets, "walk", lambda *a: pytest.fail("browse must not walk source"))
    d = client.get("/api/browse/directories", params={"library_id": lib["library_id"]}).json()
    assert d["items"] == [{"name": "other", "relative_path": "other"}]
    assert (
        browse(client, library_ids=[lib["library_id"]], directory="other", path_text="blue.png")[
            "total_count"
        ]
        == 0
    )
    one = browse(client, library_ids=[lib["library_id"]], directory="other", path_text="duplicate.png")[
        "items"
    ][0]
    assert one["relative_path"] == "other/duplicate.png"
    folders = [{"library": lib["library_id"], "directory": directory} for directory in ("", "other")]
    union = browse(client, folder_scopes=folders, recursive=False)
    assert union["total_count"] == 1
    assert browse(client, folder_scopes=folders[:1], recursive=False, path_text="duplicate.png")["total_count"] == 0
    assert browse(client, folder_scopes=folders, recursive=False, path_text="duplicate.png")["total_count"] == 1
    assert client.post("/api/browse/assets", json={
        "folder_scopes": [{"library": lib["library_id"], "directory": "../other"}]
    }).status_code == 422
    assert browse(client)["total_count"] == 1
    assert (
        client.get(
            "/api/browse/directories", params={"library_id": lib["library_id"], "directory": "../"}
        ).status_code
        == 422
    )
    assert client.post("/api/browse/assets", json={"directory": "other"}).status_code == 422


def test_favorite_note_revision_undo_idempotency_and_projection_independence(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    route = f"/api/assets/{aid}/organization"
    assert client.get(route).json()["revision"] == 0
    with container.store.read() as tx:
        catalog = container.store.revision(tx)
    body = {"expected_revision": 0, "favorite": True, "note": "少量个人备注"}
    first = post(client, route, body, key="save")
    assert post(client, route, body, key="save") == first
    assert client.post(route, json=body, headers={"Idempotency-Key": "other-tab"}).status_code == 409
    assert browse(client, favorite=True)["total_count"] == 1
    undone = post(client, route + "/undo", {"expected_revision": 1, "event_id": first["event_id"]})
    assert undone["note"] == "" and not undone["favorite"] and undone["revision"] == 2
    assert (
        client.post(
            route + "/undo",
            json={"expected_revision": 1, "event_id": first["event_id"]},
            headers={"Idempotency-Key": "stale-undo"},
        ).status_code
        == 409
    )
    assert browse(client, favorite=True)["total_count"] == 0
    with container.store.read() as tx:
        assert container.store.revision(tx) == catalog
        assert container.store.revision(tx, "asset_user") == 2
        assert tx.connection.execute(text("SELECT count(*) FROM retrieval_consumptions")).scalar() == 0


def test_sort_cursor_invalidated_by_user_facts_and_file_metadata(container, client, source):
    import os

    Image.new("RGB", (30, 40), "green").save(source / "green.png")
    lib = setup(container, client, source)
    first = browse(client, sort="name_asc", limit=1)
    assert first["items"][0]["display_name"] == "blue.png"
    assert (
        browse(client, sort="name_asc", cursor=first["next_cursor"], limit=1)["items"][0]["display_name"]
        == "green.png"
    )
    aid = first["items"][0]["asset_id"]
    post(client, f"/api/assets/{aid}/organization", {"expected_revision": 0, "favorite": True, "note": ""})
    assert (
        client.post(
            "/api/browse/assets", json={"sort": "name_asc", "limit": 1, "cursor": first["next_cursor"]}
        ).status_code
        == 409
    )
    first = browse(client, sort="modified_asc", limit=1)
    before = first["catalog"]
    stat = (source / "blue.png").stat()
    os.utime(source / "blue.png", ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))
    with container.store.write() as tx:
        container.workflows.queue(tx, lib["library_id"], True)
    run_worker(container, once=True)
    assert browse(client)["catalog"] > before
    assert (
        client.post(
            "/api/browse/assets", json={"sort": "modified_asc", "limit": 1, "cursor": first["next_cursor"]}
        ).status_code
        == 409
    )


def test_browser_thumbnail_uses_native_bytes_and_checks_visibility(container, client, source, monkeypatch):
    from io import BytesIO

    lib = setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    route = f"/api/browse/assets/{aid}/thumbnail"
    raw = BytesIO()
    Image.new("RGB", (16, 12), "blue").save(raw, "WEBP", lossless=True)
    monkeypatch.setattr(container.assets.files, "thumbnail", lambda ref: raw.getvalue())

    result = client.get(route)
    assert result.status_code == 200
    assert result.headers["content-type"] == "image/webp"
    assert result.headers["cache-control"] == "no-store"
    assert result.content == raw.getvalue()

    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:id"), {"id": aid})
    assert client.get(route).status_code == 404
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=0 WHERE asset_id=:id"), {"id": aid})
    assert client.get(route).status_code == 200
    post(client, f"/api/libraries/{lib['library_id']}/disable", {"expected_revision": lib["revision"]})
    assert client.get(route).status_code == 404


def test_hidden_and_disabled_roots_excluded_without_taxonomy(container, client, source):
    lib = setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:a"), {"a": aid})
        container.store.bump(tx)
    assert browse(client)["total_count"] == 0
    assert not container.tags.enabled
    post(
        client,
        f"/api/assets/{aid}/organization",
        {"expected_revision": 0, "favorite": True, "note": "隐藏仍保留事实"},
    )
    assert browse(client, favorite=True)["total_count"] == 0
    post(client, f"/api/libraries/{lib['library_id']}/disable", {"expected_revision": lib["revision"]})
    assert client.post("/api/browse/assets", json={"library_ids": [lib["library_id"]]}).status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"min_bytes": 10, "max_bytes": 1},
        {"directory": "C:/private"},
        {"modified_from": "2026-10-29T12:00:00"},
        {"favorite": 1},
    ],
)
def test_browse_rejects_invalid_filters(client, body):
    assert client.post("/api/browse/assets", json=body).status_code == 422


def test_organization_backup_restores_and_rejects_rehashed_broken_chain(container, client, source, tmp_path):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    route = f"/api/assets/{aid}/organization"
    post(client, route, {"expected_revision": 0, "favorite": True, "note": "original"})
    post(client, route, {"expected_revision": 1, "favorite": False, "note": "changed"})
    backup = tmp_path / "backup"
    maintenance().backup(container.store, container.settings.data_dir, backup)
    maintenance().restore(backup, tmp_path / "restored")
    restored = build(container.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    try:
        with restored.store.read() as tx:
            assert restored.assets.organization(tx, aid)["note"] == "changed"
    finally:
        restored.store.engine.dispose()
    dbpath = backup / "pvi.sqlite3"
    with sqlite3.connect(dbpath) as db:
        trigger = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='immutable_asset_organization'"
        ).fetchone()[0]
        db.execute("DROP TRIGGER immutable_asset_organization")
        row = db.execute("SELECT data_json FROM asset_organization_events WHERE revision=2").fetchone()
        value = json.loads(row[0])
        value["previous_event_id"] = None
        db.execute(
            "UPDATE asset_organization_events SET previous_event_id=NULL,data_json=?,checksum=? WHERE revision=2",
            (canonical(value), checksum(value)),
        )
        db.execute(trigger)
    manifest = backup / "manifest.json"
    data = json.loads(manifest.read_text())
    data["files"]["pvi.sqlite3"] = hashlib.sha256(dbpath.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(data))
    with pytest.raises(PVIError) as exc:
        maintenance().restore(backup, tmp_path / "rejected")
    assert exc.value.code == "BACKUP_CORRUPT"


def test_concurrent_organization_writes_have_one_winner(container, client, source):
    from concurrent.futures import ThreadPoolExecutor

    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    route = f"/api/assets/{aid}/organization"

    def save(index):
        return client.post(
            route,
            json={"expected_revision": 0, "favorite": True, "note": str(index)},
            headers={"Idempotency-Key": f"tab-{index}"},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(save, [1, 2])) == [200, 409]
    assert client.get(route).json()["revision"] == 1


def test_schema20_upgrade_adds_empty_organization_without_reinterpreting_assets(tmp_path):
    from alembic import command
    from alembic.config import Config

    from pvi_core.platform.adapters.database import Database

    store = Database(tmp_path / "old")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as tx:
        cfg.attributes["connection"] = tx
        command.upgrade(cfg, "0020_ingest_handoffs")
        tx.execute(
            text("INSERT INTO assets VALUES('kept',:sha,'PNG',1,1,NULL,'synthetic',NULL)"), {"sha": "a" * 64}
        )
    store.initialize()
    try:
        with store.read() as tx:
            assert store.schema_version() == SCHEMA_HEAD
            assert (
                tx.connection.execute(text("SELECT sha256 FROM assets WHERE asset_id='kept'")).scalar()
                == "a" * 64
            )
            assert tx.connection.execute(text("SELECT count(*) FROM asset_organization_events")).scalar() == 0
            assert store.revision(tx, "asset_user") == 0
    finally:
        store.engine.dispose()


def test_review_runtime_rejects_rehashed_broken_parent(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    route = f"/api/assets/{aid}/organization"
    post(client, route, {"expected_revision": 0, "favorite": True, "note": "one"})
    post(client, route, {"expected_revision": 1, "favorite": False, "note": "two"})
    with container.store.write() as tx:
        trigger = tx.connection.execute(
            text("SELECT sql FROM sqlite_master WHERE name='immutable_asset_organization'")
        ).scalar()
        tx.connection.execute(text("DROP TRIGGER immutable_asset_organization"))
        row = tx.connection.execute(
            text("SELECT data_json FROM asset_organization_events WHERE revision=2")
        ).scalar()
        value = json.loads(row)
        value["previous_event_id"] = None
        tx.connection.execute(
            text(
                "UPDATE asset_organization_events SET previous_event_id=NULL,data_json=:d,checksum=:h WHERE revision=2"
            ),
            {"d": canonical(value), "h": checksum(value)},
        )
        tx.connection.execute(text(trigger))
    assert client.get(route).status_code == 409
    assert client.post("/api/browse/assets", json={"favorite": False}).status_code == 409
    assert (
        client.post(
            route,
            json={"expected_revision": 2, "favorite": True, "note": "must not append"},
            headers={"Idempotency-Key": "corrupt-write"},
        ).status_code
        == 409
    )


def test_review_unicode_filename_search(container, client, source):
    Image.new("RGB", (10, 10), "green").save(source / "ÉCLAIR.png")
    setup(container, client, source)
    assert browse(client, path_text="ÉCLAIR")["total_count"] == 1


def test_review_modified_bounds_are_exact_at_microseconds(container, client, source):
    from datetime import datetime, timezone

    setup(container, client, source)
    when = datetime(2026, 10, 29, 12, 0, 0, 123457, tzinfo=timezone.utc)
    delta = when - datetime(1970, 1, 1, tzinfo=timezone.utc)
    ns = (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_files SET mtime_ns=:n"), {"n": ns})
    assert browse(client, modified_from=when.isoformat())["total_count"] == 1
    assert browse(client, modified_before=when.isoformat())["total_count"] == 0


@pytest.mark.parametrize(
    "body",
    [
        {"max_bytes": 10**100},
        {"modified_from": "9999-01-01T00:00:00Z"},
        {"modified_from": "0001-01-01T00:00:00+14:00"},
    ],
)
def test_review_out_of_storage_range_is_validation_error(client, body):
    assert client.post("/api/browse/assets", json=body).status_code == 422


def test_review_directory_prefix_and_all_sort_pages(container, client, source):
    for directory, color, shape in [
        ("a", "red", (20, 30)),
        ("ab", "green", (30, 40)),
        ("a/deep", "yellow", (40, 50)),
    ]:
        folder = source / directory
        folder.mkdir(parents=True)
        Image.new("RGB", shape, color).save(folder / "same.png")
    lib = setup(container, client, source)
    assert browse(client, library_ids=[lib["library_id"]], directory="a", recursive=False)["total_count"] == 1
    assert browse(client, library_ids=[lib["library_id"]], directory="a", recursive=True)["total_count"] == 2
    assert browse(client, library_ids=[lib["library_id"]], directory="ab", recursive=True)["total_count"] == 1
    scoped = {"library_ids": [lib["library_id"]], "directory": "a", "sort": "path_desc"}
    by_path = browse(client, **scoped, limit=1)
    assert by_path["items"][0]["relative_path"] == "a/same.png"
    assert browse(client, **scoped, limit=1, cursor=by_path["next_cursor"])["items"][0][
        "relative_path"
    ] == "a/deep/same.png"
    for key in ("name", "imported", "modified", "bytes", "area"):
        for direction in ("asc", "desc"):
            sort = key + "_" + direction
            expected = [row["asset_id"] for row in browse(client, sort=sort)["items"]]
            found = []
            cursor = None
            while True:
                page = browse(client, sort=sort, limit=1, cursor=cursor)
                found.extend(row["asset_id"] for row in page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
            assert found == expected and len(set(found)) == 4


def test_review_undo_redo_and_multi_asset_backup_remain_valid(container, client, source, tmp_path):
    Image.new("RGB", (30, 40), "red").save(source / "red.png")
    setup(container, client, source)
    expected = {}
    for asset in browse(client)["items"]:
        route = f"/api/assets/{asset['asset_id']}/organization"
        first = post(
            client, route, {"expected_revision": 0, "favorite": True, "note": "saved " + asset["asset_id"]}
        )
        undone = post(client, route + "/undo", {"expected_revision": 1, "event_id": first["event_id"]})
        redone = post(client, route + "/undo", {"expected_revision": 2, "event_id": undone["event_id"]})
        assert redone["note"] == first["note"] and redone["favorite"]
        expected[asset["asset_id"]] = redone
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "undo-backup")
    maintenance().restore(tmp_path / "undo-backup", tmp_path / "undo-restored")
    restored = build(container.settings.model_copy(update={"data_dir": tmp_path / "undo-restored"}))
    try:
        with restored.store.read() as tx:
            for aid, value in expected.items():
                assert restored.assets.organization(tx, aid) == value
    finally:
        restored.store.engine.dispose()


def test_review_malformed_event_kind_is_fail_closed(container, client, source, tmp_path):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    route = f"/api/assets/{aid}/organization"
    post(client, route, {"expected_revision": 0, "favorite": False, "note": "one"})
    with container.store.write() as tx:
        sql = tx.connection.execute(
            text("SELECT sql FROM sqlite_master WHERE name='immutable_asset_organization'")
        ).scalar()
        tx.connection.execute(text("DROP TRIGGER immutable_asset_organization"))
        data = json.loads(
            tx.connection.execute(text("SELECT data_json FROM asset_organization_events")).scalar()
        )
        data["kind"] = []
        tx.connection.execute(
            text("UPDATE asset_organization_events SET data_json=:d,checksum=:h"),
            {"d": canonical(data), "h": checksum(data)},
        )
        tx.connection.execute(text(sql))
    result = client.get(route)
    assert result.status_code == 409 and result.json()["error"]["code"] == "ORGANIZATION_CORRUPT"
    with pytest.raises(PVIError) as exc:
        maintenance().backup(container.store, container.settings.data_dir, tmp_path / "bad-kind")
    assert exc.value.code == "BACKUP_CORRUPT"


@pytest.mark.parametrize("damage", ["wrong", "missing", "malformed", "fractional"])
def test_review_runtime_watermark_corruption_cannot_accept_new_user_facts(
    container, client, source, tmp_path, damage
):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    route = f"/api/assets/{aid}/organization"
    post(client, route, {"expected_revision": 0, "favorite": True, "note": "retained"})
    with container.store.write() as tx:
        if damage == "missing":
            tx.connection.execute(text("DELETE FROM revisions WHERE name='asset_user'"))
        else:
            tx.connection.execute(
                text("UPDATE revisions SET value=:v WHERE name='asset_user'"),
                {"v": {"wrong": 0, "malformed": "invalid", "fractional": 1.5}[damage]},
            )
    assert client.get(route).status_code == 409
    assert client.post("/api/browse/assets", json={}).status_code == 409
    result = client.post(
        route,
        json={"expected_revision": 1, "favorite": False, "note": "must not append"},
        headers={"Idempotency-Key": "bad-watermark"},
    )
    assert result.status_code == 409
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_organization_events")).scalar() == 1
    with pytest.raises(PVIError) as exc:
        maintenance().backup(container.store, container.settings.data_dir, tmp_path / "bad-watermark-backup")
    assert exc.value.code == "BACKUP_CORRUPT"



def test_thumbnail_rejects_redirected_cache_root(container, tmp_path, monkeypatch):
    root = container.settings.data_dir / "thumbnails"
    outside = tmp_path / "other-cache"
    outside.mkdir()
    (outside / "fixture.png").write_bytes(b"another cache")
    resolve = Path.resolve

    def linked(path, *args, **kwargs):
        if path == root:
            return outside
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", linked)
    with pytest.raises(PVIError, match="Thumbnail unavailable"):
        container.assets.files.thumbnail("fixture.png")


def test_folder_scope_excludes_file_sources_before_deduplication(container, client, source, tmp_path):
    from PIL import Image
    from sqlalchemy import text

    nested = source / "skip"
    sibling = source / "skip-other"
    nested.mkdir()
    sibling.mkdir()
    Image.new("RGB", (17, 19), "red").save(nested / "excluded.png")
    Image.new("RGB", (16, 19), "green").save(sibling / "keep.png")
    first = setup(container, client, source)
    other = tmp_path / "other-library"
    other.mkdir()
    (other / "copy.png").write_bytes((source / "blue.png").read_bytes())
    with container.store.write() as tx:
        second = container.assets.register(tx, str(other), "Other")
        container.workflows.queue(tx, second["library_id"], catalog_only=True)
    run_worker(container, once=True)
    roots = [{"library": first["library_id"]}, {"library": second["library_id"]}]
    rejected = roots[0] | {"directory": "skip", "exclude": True}
    def by_name(payload):
        return {row["display_name"] for row in browse(client, **payload)["items"]}

    assert by_name({"folder_scopes": [rejected]}) == {"copy.png", "keep.png"}
    assert by_name({"folder_scopes": [roots[0] | {"exclude": True}]}) == {"copy.png"}
    assert by_name({"folder_scopes": [roots[0], rejected]}) == {"blue.png", "keep.png"}
    assert by_name({"folder_scopes": [roots[0], rejected], "recursive": False}) == {"blue.png"}
    assert not by_name({"folder_scope_empty": True})
    assert browse(client)["total_count"] == 3

    items = browse(client)["items"]
    with container.store.write() as tx:
        for n, item in enumerate(items):
            aid = item["asset_id"]
            tx.connection.execute(text("INSERT INTO people_scans VALUES(:a,'fixture')"), {"a": aid})
            tx.connection.execute(text("INSERT INTO people_faces VALUES(:n,:id,:a,'[0,0,4,4]',X'00',X'00')"),
                                  {"n": n, "id": aid + "-face", "a": aid})
    filters = {"folder_scopes": [roots[0] | {"exclude": True}]}
    for response in (
        client.post("/api/browse/home", json={"filters": filters, "page_offset": 0}),
        client.post("/api/browse/gallery-scope", json={"area": "people", "filters": filters}),
    ):
        assert response.status_code == 200, response.text
        assert [item["display_name"] for item in response.json()["items"]] == ["copy.png"]

    for item in items:
        aid = item["asset_id"]
        result = client.post(f"/api/assets/{aid}/feedback", json={"expected_revision":0,"rating":4,"favorite":True},
                             headers={"Idempotency-Key":"feedback-"+aid})
        assert result.is_success, result.text
    for view in ("favorites", "rated", "history"):
        rule = {"area":"mine","view":view,"filters":filters}
        result = client.post("/api/browse/gallery-scope", json=rule)
        assert result.is_success, result.text
        assert [r["display_name"] for r in result.json()["items"]] == ["copy.png"]
        empty = client.post("/api/browse/gallery-scope", json=rule | {"filters":{"folder_scope_empty": True}})
        assert empty.json()["total_count"] == 0
