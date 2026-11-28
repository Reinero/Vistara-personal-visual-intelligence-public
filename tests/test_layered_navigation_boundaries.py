"""Exact P4 result-set cardinalities; metadata only, no browser or real originals."""

import pytest
from sqlalchemy import text
from test_browse_navigation import nav
from test_manual_album_capacity import seed_full_album

from services.worker.main import run_worker


@pytest.mark.parametrize("count", [0, 1, 21, 201])
@pytest.mark.parametrize("kind", ["CATALOG", "MANUAL_ALBUM", "SMART_ALBUM"])
def test_layered_exact_result_boundaries(container, client, tmp_path, count, kind):
    container.settings.modules.collections = True
    container.collections.enabled = True
    if count:
        manual = seed_full_album(container, client, tmp_path, count=count)
        # The shared capacity fixture intentionally adds one non-member. Remove
        # that synthetic row so catalog and smart cardinality are also exact.
        with container.store.write() as tx:
            for table in ("asset_files", "asset_visibility", "assets"):
                tx.connection.execute(
                    text(f"DELETE FROM {table} WHERE asset_id=:i"),
                    {"i": f"bench-asset-{count:05d}"},
                )
            container.store.bump(tx)
    else:
        with container.store.write() as tx:
            manual = container.manual_albums.create(tx, {"name": "empty boundaries"})
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM assets")).scalar_one() == count

    if kind == "CATALOG":
        origin = {"kind": kind, "filters": {"sort": "imported_asc"}}

        def page(cursor=None):
            return client.post(
                "/api/browse/assets",
                json={"sort": "imported_asc", "limit": 200, "cursor": cursor},
            )

    elif kind == "MANUAL_ALBUM":
        current = client.get(f"/api/manual-albums/{manual['album_id']}")
        assert current.status_code == 200, current.text
        origin = {
            "kind": kind,
            "album_id": manual["album_id"],
            "expected_album_revision": current.json()["revision"],
            "visibility": "VISIBLE",
        }

        def page(cursor=None):
            return client.get(
                f"/api/manual-albums/{manual['album_id']}/members",
                params={"limit": 200, "visibility": "VISIBLE", **({"cursor": cursor} if cursor else {})},
            )

    else:
        container.tags.enabled = True
        with container.store.write() as tx:
            container.tag_governance.create_concept(
                tx, {"canonical_name": "Absent", "slug": "absent", "type": "general", "aliases": []}
            )
            container.tag_projection.rebuild(tx, upgrade=True)
        run_worker(container, once=True)
        normalized = client.post("/api/query/normalize", json={"text": "NOT canonical:absent"})
        assert normalized.status_code == 200, normalized.text
        definition = {
            "version": 2,
            "name": "exact confirmed boundaries",
            "query_schema_version": 3,
            "label_scope": "CONFIRMED",
            "prediction_scope": None,
            "filter_expression": normalized.json()["expression"],
            "library_scope": {"mode": "ALL_ENABLED", "ids": []},
            "include_hidden": False,
            "sort": "imported_asc",
        }
        preview = container.albums.preview(definition)
        with container.store.write() as tx:
            smart = container.albums.save(tx, definition, preview["preview_token"])
        origin = {"kind": kind, "album_id": smart["album_id"], "expected_album_revision": smart["revision"]}

        def page(cursor=None):
            return client.get(
                f"/api/albums/{smart['album_id']}/items",
                params={"limit": 200, **({"cursor": cursor} if cursor else {})},
            )

    first = page()
    assert first.status_code == 200, first.text
    result = first.json()
    assert result.get("total_count", result.get("count")) == count
    expected = result["items"]
    assert len(expected) == min(count, 200)
    if count == 201:
        assert result["next_cursor"]
        following = page(result["next_cursor"])
        assert following.status_code == 200, following.text
        assert len(following.json()["items"]) == 1
        assert following.json()["next_cursor"] is None
        expected += following.json()["items"]
    else:
        assert result["next_cursor"] is None
    ids = [item["asset_id"] for item in expected]
    assert len(ids) == len(set(ids)) == count

    if count == 0:
        rejected = nav(client, "missing-boundary-asset", origin, status=409)
        assert rejected["error"]["code"] == "NAVIGATION_CURRENT_UNAVAILABLE"
        qualified = client.post(
            "/api/browse/renditions/query",
            json={"origin": origin, "asset_ids": ["missing-boundary-asset"]},
        )
        assert qualified.status_code == 200, qualified.text
        assert qualified.json()["items"] == []
        assert qualified.json()["unavailable_ids"] == ["missing-boundary-asset"]
        return

    # Both ends, the 20/21 boundary, and the actual 200/201 API-page boundary.
    positions = sorted({0, count - 1, *([19, 20] if count >= 21 else []), *([199, 200] if count == 201 else [])})
    for index in positions:
        opened = nav(client, ids[index], origin)
        assert opened["current"]["asset_id"] == ids[index]
        assert opened["total_count"] == count
        for action, target in (
            ("PREVIOUS", max(0, index - 1)),
            ("NEXT", min(count - 1, index + 1)),
            ("FIRST", 0),
            ("LAST", count - 1),
        ):
            moved = nav(client, ids[index], origin, action, opened["context"])
            assert moved["current"]["asset_id"] == ids[target]
            assert moved["total_count"] == count
            assert moved["at_first"] is (target == 0)
            assert moved["at_last"] is (target == count - 1)
            assert (moved["previous"]["asset_id"] if moved["previous"] else None) == (
                ids[target - 1] if target else None
            )
            assert (moved["next"]["asset_id"] if moved["next"] else None) == (
                ids[target + 1] if target + 1 < count else None
            )
