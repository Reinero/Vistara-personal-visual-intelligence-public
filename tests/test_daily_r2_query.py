# ruff: noqa: F811
"""R2 composition tests use only generated images and synthetic model identities."""

import copy
import hashlib
import json
import sqlite3

import pytest
from PIL import Image
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_browse_navigation import media, nav
from test_local_browse import setup
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401
from test_tag_projection import projected  # noqa: F401

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.types import PVIError
from pvi_core.workflows.catalog_query import EMPTY_EXPRESSION


def query(api, filters=None, tag=None, **kw):
    body = {
        "filters": filters or {},
        "filter_query": tag,
        "query_schema_version": 3,
        "label_scope": "EFFECTIVE",
        "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
        **kw,
    }
    response = api.post("/api/browse/query", json=body)
    assert response.status_code == 200, response.text
    return response.json(), body


def definition(filters=None, expression=None):
    filters = BrowseFilters.model_validate(filters or {}).model_dump(mode="json")
    return {
        "version": 3,
        "name": "Daily synthetic",
        "query_schema_version": 3,
        "label_scope": "CONFIRMED",
        "prediction_scope": None,
        "filter_expression": expression or EMPTY_EXPRESSION,
        "library_scope": {
            "mode": "FIXED_IDS" if filters["library_ids"] else "ALL_ENABLED",
            "ids": filters["library_ids"],
        },
        "include_hidden": False,
        "sort": filters["sort"],
        "browse_filters": filters,
    }


def save(api, value):
    response = api.post("/api/albums/preview", json={"definition": value})
    assert response.status_code == 200, response.text
    body = {"definition": value, "preview_token": response.json()["preview_token"]}
    return post(api, "/api/albums", body, status=201)


def test_pure_query_works_without_taxonomy_and_same_copy_binding(container, client, source):
    (source / "inner").mkdir()
    (source / "inner" / "copy.png").write_bytes((source / "blue.png").read_bytes())
    Image.new("RGB", (18, 20), "red").save(source / "red.png")
    lib = setup(container, client, source)
    assert not container.tags.enabled
    empty, _ = query(
        client, {"library_ids": [lib["library_id"]], "directory": "inner", "path_text": "blue.png"}
    )
    assert empty["total_count"] == 0
    result, body = query(client, {"sort": "name_asc"}, limit=1)
    assert result["items"][0]["display_name"] == "blue.png"
    second, _ = query(client, {"sort": "name_asc"}, limit=1, cursor=result["next_cursor"])
    assert second["items"][0]["display_name"] == "red.png"
    body["filter_query"] = "user:blue"
    assert client.post("/api/browse/query", json=body).status_code == 503


def test_combined_query_truth_order_cursors_and_query_navigation(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    result, body = query(api, {"sort": "name_asc"}, "raw_tag:test_shape", limit=1)
    assert result["total_count"] == 4 and result["unknown_count"] == 0
    rows = result["items"]
    cursor = result["next_cursor"]
    while cursor:
        page, _ = query(api, body["filters"], body["filter_query"], limit=1, cursor=cursor)
        rows += page["items"]
        cursor = page["next_cursor"]
    assert [r["display_name"] for r in rows] == sorted(r["display_name"] for r in rows)
    assert len({r["asset_id"] for r in rows}) == 4
    origin = {k: v for k, v in body.items() if k not in {"limit", "cursor"}} | {"kind": "QUERY"}
    opened = nav(api, rows[1]["asset_id"], origin)
    assert opened["previous"]["asset_id"] == rows[0]["asset_id"]
    assert opened["next"]["asset_id"] == rows[2]["asset_id"]
    assert media(api, opened["current"]).status_code == 200
    qualified = api.post(
        "/api/browse/renditions/query", json={"origin": origin, "asset_ids": [rows[0]["asset_id"]]}
    ).json()
    assert len(qualified["items"]) == 1
    with c.store.write() as tx:
        c.assets.organize(tx, rows[0]["asset_id"], expected=0, favorite=True, note="")
    assert api.post("/api/browse/query", json=body | {"cursor": result["next_cursor"]}).status_code == 409
    nav(api, opened["current"]["asset_id"], origin, "NEXT", opened["context"], status=409)
    assert media(api, opened["current"]).status_code == 409
    favorites, _ = query(api, {"favorite": True}, body["filter_query"])
    assert [r["asset_id"] for r in favorites["items"]] == [rows[0]["asset_id"]]


def test_not_unprocessed_is_unknown_inside_base_scope(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.read() as tx:
        lib = c.assets.libraries(tx)[0]
    from pathlib import Path

    Image.new("RGB", (23, 37), "purple").save(Path(lib["root"]) / "unprocessed.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, lib["library_id"], True)
    drain(c)
    result, _ = query(api, {"path_text": "unprocessed.png"}, "NOT raw_tag:test_shape")
    assert result["count"] == 0 and result["unknown_count"] == 1


def test_base_album_without_taxonomy_full_rule_and_scope_offline(container, client, source, monkeypatch):
    lib = setup(container, client, source)
    container.collections.enabled = True
    monkeypatch.setattr(
        container.tags.sources,
        "pointer",
        lambda *args: pytest.fail("pure album must not read tag source state"),
    )
    value = definition({"library_ids": [lib["library_id"]], "path_text": "blue.png", "sort": "bytes_asc"})
    album = save(client, value)
    aid = album["album_id"]
    response = client.get(f"/api/albums/{aid}").json()
    assert response["execution_available"] and response["definition"] == value
    result = client.get(f"/api/albums/{aid}/items").json()
    assert result["count"] == 1
    origin = {"kind": "SMART_ALBUM", "album_id": aid, "expected_album_revision": 1}
    opened = nav(client, result["items"][0]["asset_id"], origin)
    assert media(client, opened["current"]).status_code == 200
    with container.store.write() as tx:
        container.workflows.set_enabled(tx, lib["library_id"], False, lib["revision"])
    result = client.get(f"/api/albums/{aid}/items").json()
    assert result["count"] == 0 and result["scope_status"] == "SCOPE_UNAVAILABLE"


def test_favorite_invalidates_album_preview_without_catalog_change(container, client, source):
    setup(container, client, source)
    container.collections.enabled = True
    value = definition({"favorite": True})
    preview = client.post("/api/albums/preview", json={"definition": value}).json()
    rows, _ = query(client)
    post(
        client,
        f"/api/assets/{rows['items'][0]['asset_id']}/organization",
        {"expected_revision": 0, "favorite": True, "note": ""},
    )
    post(client, "/api/albums", {"definition": value, "preview_token": preview["preview_token"]}, status=409)


@pytest.mark.parametrize("fault", ["scope", "sort", "hidden", "extra", "old_version"])
def test_mixed_album_never_silently_discards_conditions(container, client, source, fault):
    lib = setup(container, client, source)
    container.collections.enabled = True
    value = definition()
    if fault == "scope":
        value["browse_filters"]["library_ids"] = [lib["library_id"]]
    elif fault == "sort":
        value["sort"] = "name_asc"
    elif fault == "hidden":
        value["include_hidden"] = True
    elif fault == "extra":
        value["browse_filters"]["surprise"] = True
    else:
        value["version"] = 2
    assert client.post("/api/albums/preview", json={"definition": value}).status_code == 422


def test_v3_album_backup_roundtrip_and_lower_manifest_refused(container, client, source, tmp_path):
    setup(container, client, source)
    container.collections.enabled = True
    value = definition({"path_text": "blue.png", "sort": "name_desc"})
    album = save(client, value)
    destination = tmp_path / "backup"
    maintenance().backup(container.store, container.settings.data_dir, destination)
    manifest = json.loads((destination / "manifest.json").read_text())
    assert manifest["format_version"] == 5
    restored_path = tmp_path / "restored"
    maintenance().restore(destination, restored_path)
    settings = container.settings.model_copy(
        update={
            "data_dir": restored_path,
            "modules": container.settings.modules.model_copy(update={"collections": True}),
        }
    )
    restored = build(settings)
    try:
        with restored.store.read() as tx:
            restored_album = restored.collections.get(tx, album["album_id"])
            assert restored_album["definition"] == value
            assert restored.albums.execute(tx, value)["count"] == 1
    finally:
        restored.store.engine.dispose()
    legacy = copy.deepcopy(manifest)
    legacy["format_version"] = 4
    legacy["schema"]["required_formats"].pop("smart_album_definition")
    (destination / "manifest.json").write_text(json.dumps(legacy))
    target = tmp_path / "forged-target"
    with pytest.raises(PVIError, match="混合查询相册"):
        maintenance().restore(destination, target)
    assert not target.exists()


def test_backup_rejects_resigned_v3_scope_mismatch(container, client, source, tmp_path):
    setup(container, client, source)
    container.collections.enabled = True
    album = save(client, definition())
    destination = tmp_path / "backup"
    maintenance().backup(container.store, container.settings.data_dir, destination)
    from pvi_core.kernel.tag_types import canonical, checksum

    database = destination / "pvi.sqlite3"
    with sqlite3.connect(database) as db:
        raw = db.execute(
            "SELECT definition_json FROM albums WHERE album_id=?", (album["album_id"],)
        ).fetchone()[0]
        value = json.loads(raw)
        value["browse_filters"]["favorite"] = "true"
        for table in ("albums", "album_revisions"):
            db.execute(
                f"UPDATE {table} SET definition_json=?,checksum=? WHERE album_id=?",
                (canonical(value), checksum(value), album["album_id"]),
            )
    manifest = json.loads((destination / "manifest.json").read_text())
    manifest["files"]["pvi.sqlite3"] = hashlib.sha256(database.read_bytes()).hexdigest()
    (destination / "manifest.json").write_text(json.dumps(manifest))
    target = tmp_path / "forged"
    with pytest.raises(PVIError):
        maintenance().restore(destination, target)
    assert not target.exists()


def test_mixed_album_keeps_tag_base_rule_and_exact_copy_through_restore(dual, tmp_path):
    from pathlib import Path

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    c.collections.enabled = True
    with c.store.read() as tx:
        lib = c.assets.libraries(tx)[0]
    root = Path(lib["root"])
    (root / "chosen").mkdir()
    (root / "chosen" / "chosen-copy.png").write_bytes((root / "one.png").read_bytes())
    with c.store.write() as tx:
        c.workflows.queue(tx, lib["library_id"], True)
    drain(c)
    filters = {"library_ids": [lib["library_id"]], "directory": "chosen", "sort": "name_desc"}
    result, body = query(api, filters, "raw_tag:test_shape")
    assert result["count"] == 1
    assert result["items"][0]["relative_path"] == "chosen/chosen-copy.png"
    value = definition(filters, result["normalized_expression"])
    value.update(label_scope="EFFECTIVE", prediction_scope=body["prediction_scope"])
    album = save(api, value)
    items = api.get(f"/api/albums/{album['album_id']}/items").json()
    assert items["count"] == 1 and items["canonical_text"] == "raw_tag:test_shape"
    opened = nav(
        api,
        items["items"][0]["asset_id"],
        {
            "kind": "SMART_ALBUM",
            "album_id": album["album_id"],
            "expected_album_revision": 1,
        },
    )
    assert opened["current"]["file_id"] == items["items"][0]["file_id"]
    backup = tmp_path / "mixed-backup"
    maintenance().backup(c.store, c.settings.data_dir, backup)
    restored_path = tmp_path / "mixed-restored"
    maintenance().restore(backup, restored_path)
    settings = c.settings.model_copy(
        update={
            "data_dir": restored_path,
            "modules": c.settings.modules.model_copy(update={"collections": True}),
        }
    )
    restored = build(settings, tagger_factory=c.tagging.factory)
    try:
        with restored.store.read() as tx:
            saved = restored.collections.get(tx, album["album_id"])
            assert saved["definition"] == value
            assert restored.albums.execute(tx, value)["count"] == 1
    finally:
        restored.store.engine.dispose()


def test_new_publication_invalidates_combined_cursor_navigation_and_media(dual):
    _, api, *_ = dual
    predict(dual)
    activate(dual)
    page, body = query(api, {"sort": "area_asc"}, "raw_tag:test_shape", limit=1)
    origin = {k: v for k, v in body.items() if k not in {"limit", "cursor"}} | {"kind": "QUERY"}
    opened = nav(api, page["items"][0]["asset_id"], origin)
    activate(dual)
    response = api.post("/api/browse/query", json=body | {"cursor": page["next_cursor"]})
    assert response.status_code == 409 and response.json()["error"]["code"] == "CURSOR_STALE"
    nav(api, opened["current"]["asset_id"], origin, "NEXT", opened["context"], status=409)
    assert media(api, opened["current"]).status_code == 409


def test_mixed_album_preserves_legacy_query_version(projected):
    case, _ = projected
    c, api, *_ = case
    c.collections.enabled = True
    result, _ = query(
        api, {"path_text": "one.png"}, "canonical:test_shape", query_schema_version=2, prediction_scope=None
    )
    value = definition({"path_text": "one.png"}, result["normalized_expression"])
    value.update(query_schema_version=2, label_scope="EFFECTIVE", prediction_scope=None)
    album = save(api, value)
    meta = api.get(f"/api/albums/{album['album_id']}").json()
    assert meta["execution_available"]
    assert meta["definition"]["version"] == 3 and meta["definition"]["query_schema_version"] == 2
    items = api.get(f"/api/albums/{album['album_id']}/items").json()
    assert items["query_schema_version"] == 2 and items["count"] == 1
