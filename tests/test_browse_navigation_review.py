"""Independent navigation boundary and existing pagination compatibility checks."""

import pytest
from test_browse_navigation import nav
from test_local_browse import browse, setup
from test_manual_albums_contract import album_get, filled, members


def test_manual_window_all_positions_and_old_pagination(container, client, source):
    container.settings.modules.collections = True
    album, _ = filled(container, client, source, 3)
    current = album_get(client, album)
    old = members(client, album, visibility="VISIBLE", limit=1)
    origin = dict(
        kind="MANUAL_ALBUM",
        album_id=album["album_id"],
        expected_album_revision=current["revision"],
        visibility="VISIBLE",
    )
    expected = members(client, album, visibility="VISIBLE")["items"]
    for index, item in enumerate(expected):
        opened = nav(client, item["asset_id"], origin)
        assert opened["at_first"] == (index == 0)
        assert opened["at_last"] == (index == len(expected) - 1)
        for action, target in [
            ("NEXT", min(index + 1, 2)),
            ("PREVIOUS", max(index - 1, 0)),
            ("FIRST", 0),
            ("LAST", 2),
        ]:
            result = nav(client, item["asset_id"], origin, action, opened["context"])
            assert result["current"]["asset_id"] == expected[target]["asset_id"]
            assert result["total_count"] == 3
    second = members(client, album, visibility="VISIBLE", limit=1, cursor=old["next_cursor"])
    assert second["items"][0]["asset_id"] == expected[1]["asset_id"]
    with container.store.read() as tx:
        assert container.manual_albums.navigation_revision(tx, album["album_id"]) == current["revision"]


def test_single_item_boundaries_and_empty_filter(container, client, source):
    setup(container, client, source)
    item = browse(client)["items"][0]
    opened = nav(client, item["asset_id"])
    for action in ("NEXT", "PREVIOUS", "FIRST", "LAST"):
        result = nav(client, item["asset_id"], action=action, context=opened["context"])
        assert result["at_first"] and result["at_last"]
        assert result["previous"] is result["next"] is None
        assert result["current"]["asset_id"] == item["asset_id"]
    response = nav(client, item["asset_id"], {"kind": "CATALOG", "filters": {"min_width": 9999}}, status=409)
    assert response["error"]["code"] == "NAVIGATION_CURRENT_UNAVAILABLE"


@pytest.mark.parametrize("revision", ["catalog", "asset_user", "capability"])
def test_each_navigation_watermark_invalidates(container, client, source, revision):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    opened = nav(client, aid)
    with container.store.write() as tx:
        container.store.bump(tx, revision)
    result = nav(client, aid, action="NEXT", context=opened["context"], status=409)
    assert result["error"]["code"] == "NAVIGATION_STALE"


@pytest.mark.parametrize("count", [21, 201])
def test_manual_and_smart_cross_page_metadata(container, client, tmp_path, count):
    from test_annotations_api import post
    from test_manual_album_capacity import seed_full_album

    from services.worker.main import run_worker

    album = seed_full_album(container, client, tmp_path, count)
    current = album_get(client, album)
    origin = dict(
        kind="MANUAL_ALBUM",
        album_id=album["album_id"],
        expected_album_revision=current["revision"],
        visibility="VISIBLE",
    )
    first_page = members(client, album, visibility="VISIBLE", limit=200)
    expected = first_page["items"]
    if first_page["next_cursor"]:
        expected += members(client, album, visibility="VISIBLE", limit=200, cursor=first_page["next_cursor"])[
            "items"
        ]
    index = count - 2
    opened = nav(client, expected[index]["asset_id"], origin)
    moved = nav(client, opened["current"]["asset_id"], origin, "NEXT", opened["context"])
    assert moved["current"]["asset_id"] == expected[-1]["asset_id"]
    assert moved["at_last"] and moved["total_count"] == count

    container.tags.enabled = True
    container.collections.enabled = True
    with container.store.write() as tx:
        container.tag_governance.create_concept(
            tx, dict(canonical_name="Absent", slug="absent", type="general", aliases=[])
        )
        container.tag_projection.rebuild(tx, upgrade=True)
    run_worker(container, once=True)
    expression = client.post("/api/query/normalize", json={"text": "NOT canonical:absent"}).json()[
        "expression"
    ]
    definition = dict(
        version=2,
        name="All confirmed negatives",
        query_schema_version=3,
        label_scope="CONFIRMED",
        filter_expression=expression,
        library_scope={"mode": "ALL_ENABLED", "ids": []},
        include_hidden=False,
        sort="imported_asc",
        prediction_scope=None,
    )
    preview = client.post("/api/albums/preview", json={"definition": definition})
    assert preview.status_code == 200, preview.text
    saved = post(
        client,
        "/api/albums",
        {"definition": definition, "preview_token": preview.json()["preview_token"]},
        status=201,
    )
    origin = dict(kind="SMART_ALBUM", album_id=saved["album_id"], expected_album_revision=saved["revision"])
    page = client.get(f"/api/albums/{saved['album_id']}/items", params={"limit": 200}).json()
    ordered = page["items"]
    if page["next_cursor"]:
        ordered += client.get(
            f"/api/albums/{saved['album_id']}/items", params={"limit": 200, "cursor": page["next_cursor"]}
        ).json()["items"]
    assert len(ordered) == count + 1
    opened = nav(client, ordered[count - 1]["asset_id"], origin)
    moved = nav(client, opened["current"]["asset_id"], origin, "NEXT", opened["context"])
    assert moved["current"]["asset_id"] == ordered[count]["asset_id"]
    assert moved["total_count"] == count + 1 and moved["at_last"]
    with container.store.write() as tx:
        container.store.bump(tx, "source_registry")
    nav(client, moved["current"]["asset_id"], origin, "PREVIOUS", moved["context"], 409)


def test_media_cache_identity_reuses_only_same_scope_and_head_is_read_only(container, client, source):
    from PIL import Image
    from sqlalchemy import text

    Image.new("RGB", (20, 25), "green").save(source / "other.png")
    setup(container, client, source)
    ordered = browse(client, sort="name_asc")["items"]
    origin = {"kind": "CATALOG", "filters": {"sort": "name_asc"}}
    opened = nav(client, ordered[0]["asset_id"], origin)
    moved = nav(client, opened["current"]["asset_id"], origin, "NEXT", opened["context"])
    assert opened["next"]["media_key"] == moved["current"]["media_key"]
    assert opened["next"]["media_ticket"] != moved["current"]["media_ticket"]
    changed_scope = nav(client, ordered[1]["asset_id"], {"kind": "CATALOG", "filters": {"sort": "name_desc"}})
    assert changed_scope["current"]["media_key"] != moved["current"]["media_key"]
    with container.store.read() as tx:
        before = (
            container.store.revision(tx),
            tx.connection.execute(text("SELECT COUNT(*) FROM jobs")).scalar(),
        )
    params = {"ticket": moved["current"]["media_ticket"], "variant": "preview"}
    response = client.head("/api/browse/media", params=params)
    assert response.status_code == 200 and response.content == b""
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["X-PVI-Media"]
    with container.store.read() as tx:
        after = (
            container.store.revision(tx),
            tx.connection.execute(text("SELECT COUNT(*) FROM jobs")).scalar(),
        )
    assert before == after
    (source / "other.png").write_bytes(b"changed without catalog scan")
    assert client.head("/api/browse/media", params=params).status_code == 409
    with container.store.read() as tx:
        assert container.store.revision(tx) == before[0]
