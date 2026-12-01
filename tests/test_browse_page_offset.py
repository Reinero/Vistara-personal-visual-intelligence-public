"""A direct page and cursor traversal must see the same ordered snapshot."""
from test_auto_tags import tagged  # noqa: F401
from test_source_sets_d2 import activate, dual, predict  # noqa: F401


def test_direct_page_matches_cursor_for_catalog_and_published_sources(dual):  # noqa: F811
    _, api, profiles, *_ = dual
    predict(dual)
    activate(dual)
    source = profiles[0]["model_source_id"]
    for rule in (
        {},
        {"filter_query": "raw_tag:test_shape", "prediction_scope": {
            "selection": "FIXED_SOURCES", "source_ids": [source], "support": "ANY"
        }},
    ):
        def query(**params):
            response = api.post("/api/browse/query", json={**rule, "limit": 2, **params})
            assert response.status_code == 200, response.text
            return response.json()
        first = query()
        following = query(cursor=first["next_cursor"])
        direct = query(page_offset=2)
        assert direct == following | {"page_offset": 2}
        assert query(page_offset=50000) == direct
        assert query(page_offset=999998) == direct
        for invalid in ({"page_offset": 1}, {"page_offset": 2, "cursor": first["next_cursor"]}):
            assert api.post("/api/browse/query", json={**rule, "limit": 2, **invalid}).status_code == 422


def test_cursor_walk_rejects_catalog_change_but_fresh_offset_reads(dual):  # noqa: F811
    container, api, *_ = dual
    endpoint = "/api/browse/query"
    cursor = api.post(endpoint, json={"limit": 2}).json()["next_cursor"]
    assert cursor
    with container.store.write() as tx:
        container.store.bump(tx)
    stale = api.post(endpoint, json={"limit": 2, "cursor": cursor})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "CURSOR_STALE"
    fresh = api.post(endpoint, json={"limit": 2, "page_offset": 2})
    assert fresh.status_code == 200 and fresh.json()["page_offset"] == 2


def test_import_order_keeps_exact_count_beyond_cached_prefix(dual, monkeypatch):  # noqa: F811
    from pvi_core.assets.query_types import BrowseFilters

    container, api, _, ids, *_ = dual
    endpoint = "/api/browse/query"
    expected = api.post(endpoint, json={"limit": 10}).json()
    monkeypatch.setattr("pvi_core.assets.adapters.browse.IMPORTED_ID_CACHE_LIMIT", 2)
    with container.store.write() as tx:
        container.store.bump(tx)

    first = api.post(endpoint, json={"limit": 2}).json()
    tail = api.post(endpoint, json={"limit": 2, "cursor": first["next_cursor"]}).json()
    deep = api.post(endpoint, json={"limit": 2, "page_offset": 1_000_120}).json()
    assert first["total_count"] == tail["total_count"] == len(ids)
    assert first["items"] + tail["items"] == expected["items"]
    assert deep["items"] == tail["items"] and deep["page_offset"] == 2
    assert tail["next_cursor"] is None
    with container.store.read() as tx:
        streamed = list(container.assets.stream_browse(tx, BrowseFilters().model_dump() | {"cursor": None, "limit": 2}))
    assert streamed == [{"asset_id": item["asset_id"]} for item in expected["items"]]


def test_paged_query_matches_legacy_view_without_full_projection(dual, monkeypatch):  # noqa: F811
    from pvi_core.workflows import tag_query_pages

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    monkeypatch.setattr(tag_query_pages, "CHUNK_SIZE", 2)
    rule = {
        "filter_query": "raw_tag:test_shape AND NOT raw_tag:blue_sky",
        "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
        "limit": 2,
        "page_offset": 2,
    }
    reader = c.source_sets.pub.paged_reader
    original = c.source_sets.pub._read

    def no_full_read(*args):
        raise AssertionError("streaming query materialized the full projection")

    monkeypatch.setattr(c.source_sets.pub, "_read", no_full_read)
    paged = api.post("/api/browse/query", json=rule)
    assert paged.status_code == 200, paged.text
    projection_id = paged.json()["projection_version"]
    asset_id = paged.json()["items"][0]["asset_id"]
    params = {"projection_id": projection_id}
    sidebar = api.get("/api/browse/tag-index", params=params | {"asset_id": asset_id})
    detail = api.get(f"/api/browse/assets/{asset_id}/published-tags", params=params)
    assert sidebar.status_code == detail.status_code == 200

    monkeypatch.setattr(c.source_sets.pub, "_read", original)
    monkeypatch.setattr(c.source_sets.pub, "paged_reader", lambda tx, row: None)
    monkeypatch.setattr(c.tag_governance, "_home_tag_masks", None)
    legacy = api.post("/api/browse/query", json=rule)
    assert legacy.status_code == 200, legacy.text
    assert paged.json() == legacy.json()
    assert sidebar.json() == api.get("/api/browse/tag-index", params=params | {"asset_id": asset_id}).json()
    assert detail.json() == api.get(f"/api/browse/assets/{asset_id}/published-tags", params=params).json()

    monkeypatch.setattr(c.source_sets.pub, "paged_reader", reader)
    with c.store.write() as tx:
        chunk = c.tags.repo.rows(tx, "tag_source_chunks")[0]
        c.tags.repo.update(tx, "tag_source_chunks", {"chunk_id": chunk["chunk_id"]}, {"checksum": "corrupt"})
    corrupt = api.post("/api/browse/query", json=rule)
    assert corrupt.status_code == 409 and corrupt.json()["error"]["code"] == "TAG_ARTIFACT_INVALID"


def test_direct_page_preserves_revision_conflict(client, container, monkeypatch):
    from pvi_core.workflows.catalog_query import CatalogQuery

    execute = CatalogQuery.execute

    def change_revision(workflow, tx, body):
        page = execute(workflow, tx, body)
        with container.store.write() as writer:
            container.store.bump(writer)
        return page

    monkeypatch.setattr(CatalogQuery, "execute", change_revision)
    response = client.post("/api/browse/query", json={"page_offset": 0})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "QUERY_CONTEXT_CHANGED"


def test_direct_personal_empty_page_clamps(client):
    assert client.get("/api/browse/personal", params={"view": "favorites", "page_offset": 42}).json()["page_offset"] == 0
    assert client.get("/api/browse/personal", params={"view": "favorites", "page_offset": 999978}).json()["page_offset"] == 0
    assert client.get("/api/browse/personal", params={"view": "favorites", "page_offset": 1}).status_code == 422

def test_modified_id_stream_preserves_duplicate_file_choice_and_null_order(dual):
    from sqlalchemy import text
    from pvi_core.assets.query_types import BrowseFilters

    container, _, _, ids, *_ = dual
    with container.store.write() as tx:
        first = ids[0]
        tx.connection.execute(
            text("UPDATE asset_files SET normalized_path='b.png',mtime_ns=999 WHERE asset_id=:id"),
            {"id": first},
        )
        tx.connection.execute(
            text("""
            INSERT INTO asset_files(file_id,asset_id,library_id,normalized_path,status,mtime_ns)
            SELECT 'preferred-copy', asset_id, library_id, 'a.png', 'AVAILABLE', NULL
            FROM asset_files WHERE asset_id=:id
            """),
            {"id": first},
        )
        tx.connection.execute(
            text("UPDATE asset_files SET mtime_ns=1 WHERE asset_id=:id"),
            {"id": ids[1]},
        )
        container.store.bump(tx)
    with container.store.read() as tx:
        for name in ("modified_asc", "modified_desc"):
            for filters in (BrowseFilters(sort=name), BrowseFilters(sort_keys=[name])):
                body = filters.model_dump() | {"cursor": None, "limit": 42}
                expected = container.assets.browse(tx, body)["items"]
                actual = list(container.assets.stream_browse(tx, body))
                assert actual == [{"asset_id": item["asset_id"]} for item in expected]
                assert next(item for item in expected if item["asset_id"] == first)["mtime_ns"] is None
