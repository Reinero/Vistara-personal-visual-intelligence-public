# ruff: noqa: F401,F811
"""B3a real HTTP/SQL/media negative cases; only generated images."""

import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text
from test_auto_tags import tagged
from test_collections_hybrid import create_album
from test_local_browse import browse, setup
from test_manual_albums_contract import album_get, filled
from test_source_sets_d2 import activate, dual, predict
from test_tag_projection import projected

from services.api.app import create_app


def nav(api, aid, origin=None, action="OPEN", context=None, status=200):
    body = dict(
        version=1, action=action, origin=origin or {"kind": "CATALOG", "filters": {}}, current_asset_id=aid
    )
    if context is not None:
        body["context"] = context
    response = api.post("/api/browse/navigation", json=body)
    assert response.status_code == status, response.text
    return response.json()


def media(api, item, variant="preview"):
    return api.get("/api/browse/media", params={"ticket": item["media_ticket"], "variant": variant})


@pytest.mark.parametrize(
    "sort",
    [
        "name_asc",
        "name_desc",
        "imported_asc",
        "imported_desc",
        "modified_asc",
        "modified_desc",
        "bytes_asc",
        "bytes_desc",
        "area_asc",
        "area_desc",
    ],
)
def test_catalog_neighbors_match_existing_order(container, client, source, sort):
    for i in range(21):
        Image.new("RGB", (8, 9), (i, 50, 30)).save(source / f"{i:03}.png")
    setup(container, client, source)
    expected = browse(client, sort=sort)["items"]
    origin = {"kind": "CATALOG", "filters": {"sort": sort}}
    value = nav(client, expected[19]["asset_id"], origin)
    assert value["previous"]["asset_id"] == expected[18]["asset_id"]
    assert value["next"]["asset_id"] == expected[20]["asset_id"]
    next_value = nav(client, value["current"]["asset_id"], origin, "NEXT", value["context"])
    assert next_value["current"]["asset_id"] == expected[20]["asset_id"]
    last = nav(client, next_value["current"]["asset_id"], origin, "LAST", next_value["context"])
    assert last["at_last"] and last["next"] is None
    first = nav(client, last["current"]["asset_id"], origin, "FIRST", last["context"])
    assert first["at_first"] and first["previous"] is None
    assert media(client, first["current"], "original").status_code == 200
    assert media(client, first["next"], "original").status_code == 403

    if sort == "name_asc":
        ids = [row["asset_id"] for row in expected]
        for index, start in [(0, 0), (10, 7), (len(ids) - 1, len(ids) - 8)]:
            reply = client.post("/api/browse/navigation/adjacent", json={
                "version": 1, "action": "OPEN", "origin": origin, "current_asset_id": ids[index],
            })
            assert reply.status_code == 200, reply.text
            assert reply.json()["filmstrip"] == ids[start:start + 8]
            assert reply.json()["filmstrip_start"] == start
            assert reply.json()["position"] == index


def test_scope_exact_copy_no_fallback_and_no_writes(container, client, source):
    (source / "inner").mkdir()
    copy = source / "inner" / "copy.png"
    copy.write_bytes((source / "blue.png").read_bytes())
    lib = setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    origin = {"kind": "CATALOG", "filters": {"library_ids": [lib["library_id"]], "directory": "inner"}}
    value = nav(client, aid, origin)
    response = media(client, value["current"])
    assert response.status_code == 200
    assert json.loads(response.headers["X-PVI-Media"])["variant"] == "preview"
    assert response.headers["cache-control"] == "no-store"
    with container.store.read() as tx:
        before = container.store.revision(tx)
    copy.unlink()
    assert media(client, value["current"]).status_code == 404
    assert (source / "blue.png").exists()
    with container.store.read() as tx:
        assert container.store.revision(tx) == before


def test_tampering_stale_refresh_and_restart(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    value = nav(client, aid)
    nav(client, aid, action="NEXT", context=value["context"] + "x", status=403)
    nav(client, "foreign", action="NEXT", context=value["context"], status=403)
    nav(client, aid, {"kind": "CATALOG", "filters": {"sort": "name_asc"}}, "NEXT", value["context"], 403)
    with container.store.write() as tx:
        container.assets.organize(tx, aid, expected=0, favorite=True, note="")
    nav(client, aid, action="NEXT", context=value["context"], status=409)
    assert media(client, value["current"]).status_code == 409
    refreshed = nav(client, aid, action="REFRESH")
    assert refreshed["current"]["asset_id"] == aid
    with TestClient(create_app(container, "test-session")) as other:
        other.headers["Authorization"] = "Bearer test-session"
        nav(other, aid, action="NEXT", context=refreshed["context"], status=403)


@pytest.mark.parametrize(
    "filters",
    [{"min_width": True}, {"min_bytes": "1"}, {"max_height": 1.0}, {"recursive": 1}, {"cursor": "x"}],
)
def test_strict_input(client, filters):
    result = nav(client, "missing", {"kind": "CATALOG", "filters": filters}, status=422)
    assert result["error"]["code"] == "NAVIGATION_INPUT_INVALID"


def test_media_changed_bytes_and_cache(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    value = nav(client, aid)
    (source / "blue.png").write_bytes(b"changed")
    assert media(client, value["current"], "original").status_code == 409
    assert media(client, value["current"]).status_code == 409


def test_manual_origin(container, client, source):
    container.settings.modules.collections = True
    album, ids = filled(container, client, source, 3)
    current = album_get(client, album)
    origin = {
        "kind": "MANUAL_ALBUM",
        "album_id": album["album_id"],
        "expected_album_revision": current["revision"],
        "visibility": "VISIBLE",
    }
    value = nav(client, ids[0], origin)
    assert value["total_count"] == 3
    assert media(client, value["current"]).status_code == 200
    with container.store.write() as tx:
        container.manual_albums.control(
            tx, album["album_id"], "rename", {"expected_revision": current["revision"], "name": "new"}
        )
    nav(client, ids[0], origin, "NEXT", value["context"], 409)
    origin["expected_album_revision"] += 1
    nav(client, ids[0], origin, "REFRESH")


def test_smart_origin_and_disabled_taxonomy(projected):
    case, _ = projected
    c, api, _, aid, *_ = case
    album, _ = create_album(case)
    origin = {
        "kind": "SMART_ALBUM",
        "album_id": album["album_id"],
        "expected_album_revision": album["revision"],
    }
    value = nav(api, aid, origin)
    assert value["total_count"] == 1
    assert media(api, value["current"]).status_code == 200
    c.tags.enabled = False
    nav(api, aid, origin, status=503)
    nav(api, aid)


def test_query_origin_pins_projection_for_navigation_and_renditions(dual):
    _, api, _, ids, sid, _ = dual
    predict(dual)
    activate(dual)
    old_projection = api.get("/api/tags/source-set-state").json()["projection_id"]
    origin = {
        "kind": "QUERY",
        "filters": {},
        "filter_query": "raw_tag:test_shape",
        "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
        "expected_projection_id": old_projection,
        "expected_source_set_id": sid,
    }

    def rendition(query_origin):
        return api.post("/api/browse/renditions/query", json={"origin": query_origin, "asset_ids": [ids[0]]})

    value = nav(api, ids[0], origin)
    assert rendition(origin).status_code == 200
    empty = origin | {"filter_query": ""}
    assert nav(api, ids[0], empty, status=422)["error"]["code"] == "NAVIGATION_INPUT_INVALID"
    assert rendition(empty).status_code == 422
    wrong_set = origin | {"expected_source_set_id": "wrong-set"}
    assert rendition(wrong_set).json()["error"]["code"] == "NAVIGATION_STALE"
    activate(dual)
    assert api.get("/api/tags/source-set-state").json()["projection_id"] != old_projection
    assert nav(api, ids[0], origin, status=409)["error"]["code"] == "NAVIGATION_STALE"
    assert rendition(origin).status_code == 409
    assert media(api, value["current"]).status_code == 409
    legacy = {key: value for key, value in origin.items() if not key.startswith("expected_")}
    nav(api, ids[0], legacy)
    assert rendition(legacy).status_code == 200


def test_withdrawn_alias_rejects_in_flight_search_and_old_media_ticket(projected, monkeypatch):
    from test_annotations_api import post

    case, concept = projected
    c, api, _, asset_id, *_ = case
    name = "测试别名"
    preview = api.post(
        "/api/tags/user-aliases/preview", json={"alias": name, "concept_id": concept["concept_id"]}
    ).json()
    saved = post(
        api,
        "/api/tags/user-aliases",
        {
            "alias": name,
            "concept_id": concept["concept_id"],
            "expected_revision": preview["revision"],
            "expected_taxonomy_revision": preview["taxonomy_revision"],
        },
        status=201,
    )
    origin = {
        "kind": "QUERY",
        "filters": {},
        "query_schema_version": 2,
        "filter_query": f'tag:"{name}"',
        "expected_tag_aliases_revision": saved["revision"],
    }
    old = nav(api, asset_id, origin)
    assert media(api, old["current"]).status_code == 200
    params = {"filter_query": origin["filter_query"], "label_scope": "EFFECTIVE", "query_schema_version": 2}
    first = api.get("/api/assets", params=params).json()
    assert first["resolved_refs"] == [concept["concept_id"]]
    assert first["tag_aliases_revision"] == saved["revision"]
    with monkeypatch.context() as m:

        def withdraw(_terms):
            with c.store.write() as tx:
                c.tag_governance.user_aliases.retract(
                    tx,
                    saved["record"]["alias_id"],
                    {
                        "expected_revision": saved["revision"],
                        "expected_taxonomy_revision": saved["taxonomy_revision"],
                    },
                )

        m.setattr(c.evaluation_workflows, "record_development_searches", withdraw)
        overlap = api.get("/api/assets", params=params)
    assert overlap.status_code == 409 and overlap.json()["error"]["code"] == "QUERY_CONTEXT_CHANGED"
    assert api.get("/api/assets", params=params).json()["error"]["code"] == "UNKNOWN_CONCEPT"
    assert nav(api, asset_id, origin, status=409)["error"]["code"] == "NAVIGATION_STALE"
    assert media(api, old["current"]).status_code == 409
    canonical = {**params, "filter_query": "canonical:test_shape"}
    result = api.get("/api/assets", params=canonical).json()
    assert result["count"] == 1 and "tag_aliases_revision" not in result


def test_navigation_no_jobs_receipts_and_layered_capability_released(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    with container.store.read() as tx:
        jobs = tx.connection.execute(text("SELECT count(*) FROM jobs")).scalar()
    nav(client, aid)
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM jobs")).scalar() == jobs
    features = client.get("/api/capabilities").json()["features"]
    assert features["continuous_browse_v1"]["available"]
    assert features["layered_browse_v1"]["available"]
    r = client.post(
        "/api/browse/navigation",
        content='{"version":1,"version":1}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400


def test_smart_not_does_not_admit_unknown(projected):
    from test_annotations_api import post
    from test_collections_hybrid import definition

    from services.worker.main import run_worker

    case, _ = projected
    c, api, _, aid, source, *_ = case
    Image.new("RGB", (12, 13), "red").save(source / "unknown.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    run_worker(c, once=True)
    c.collections.enabled = True
    d = definition(api, "NOT canonical:test_shape")
    preview = api.post("/api/albums/preview", json={"definition": d})
    assert preview.status_code == 200, preview.text
    album = post(
        api, "/api/albums", {"definition": d, "preview_token": preview.json()["preview_token"]}, status=201
    )
    origin = {
        "kind": "SMART_ALBUM",
        "album_id": album["album_id"],
        "expected_album_revision": album["revision"],
    }
    ids = [a["asset_id"] for a in browse(api)["items"]]
    for identity in ids:
        assert nav(api, identity, origin, status=409)["error"]["code"] == "NAVIGATION_CURRENT_UNAVAILABLE"


def test_navigation_context_cannot_authorize_fixed_selection(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    value = nav(client, aid)
    r = client.post(
        "/api/asset-selections",
        json={"context": value["context"], "asset_ids": [aid]},
        headers={"Idempotency-Key": "navigation-is-not-selection"},
    )
    assert r.status_code == 422
