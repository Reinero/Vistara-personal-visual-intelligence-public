"""Bounded hot-path checks using a real two-source publication."""

from unittest.mock import patch

from sqlalchemy import event, text
from test_auto_tags import tagged  # noqa: F401
from test_source_sets_d2 import activate, dual, predict  # noqa: F401


def test_tag_index_reuses_masks_and_updates_visibility(dual):  # noqa: F811
    c, api, _, ids, *_ = dual
    predict(dual)
    activate(dual)
    pid = api.get("/api/tags/source-set-state").json()["projection_id"]
    endpoint = "/api/browse/tag-index"
    params = {"projection_id": pid, "source": "any", "q": "test_shape"}
    point = dict(params, asset_id=ids[0], first_paint=True)
    with patch(
        "pvi_core.workflows.browse_tag_index.published_masks", side_effect=AssertionError("global scan")
    ):
        early = api.get(endpoint, params=point).json()
    assert early["counts_pending"] and early["items"][0]["count"] is None
    first = api.get(endpoint, params=params)
    assert first.status_code == 200
    assert first.json()["items"][0]["count"] == 4

    exact = api.get(endpoint, params=point).json()
    assert "counts_pending" not in exact and exact["items"][0]["count"] == 4
    assert {r["raw_tag"] for r in early["items"]} == {r["raw_tag"] for r in exact["items"]}

    observed = []

    def trace(conn, cursor, statement, params, context, many):
        if "FROM assets a JOIN asset_visibility v" in statement:
            observed.append(statement)

    event.listen(c.store.engine, "before_cursor_execute", trace)
    try:
        assert api.get(endpoint, params=params).json() == first.json()
        assert not observed
        with c.store.write() as tx:
            tx.connection.execute(
                text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:id"), {"id": ids[0]}
            )
            c.store.bump(tx)
        next_page = api.get(endpoint, params=params)
        assert next_page.status_code == 200
        assert next_page.json()["items"][0]["count"] == 3
        assert len(observed) == 1
        assert "ORDER BY" not in observed[0] and "LIMIT" not in observed[0]
    finally:
        event.remove(c.store.engine, "before_cursor_execute", trace)
    with c.store.write() as tx:
        tx.connection.execute(text("DELETE FROM tag_raw_observations WHERE asset_id=:id"), {"id":ids[-1]})
    response = api.get(endpoint, params=params)
    assert response.status_code == 409 and response.json()["error"]["code"] == "TAG_ARTIFACT_INVALID"

def test_modified_tag_order_reused_for_adjacent_and_invalidated_on_hide(dual, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    rule = {"filters": {"sort_keys": ["modified_desc"]}, "filter_query": "raw_tag:test_shape",
            "query_schema_version": 3, "prediction_scope": {"selection": "ALL_ACTIVE", "support": "ANY", "source_ids": []}}
    response = api.post("/api/browse/home", json=rule | {"limit": 2})
    assert response.status_code == 200, response.text
    home = response.json()
    ids = [item["asset_id"] for item in home["items"]]
    assert len(ids) == 2

    lean = api.post("/api/browse/home?explanations=false", json=rule | {"limit": 2})
    assert lean.status_code == 200, lean.text
    assert all("match_explanation" in item for item in home["items"])
    assert all("match_explanation" not in item for item in lean.json()["items"])
    for key in ("total_count", "query_unknown_count", "source_coverage", "next_cursor"):
        assert lean.json()[key] == home[key]
    assert [item["asset_id"] for item in lean.json()["items"]] == ids

    with c.store.write():
        repeated = api.post("/api/browse/home", json=rule | {"limit": 2})
    assert repeated.status_code == 200, repeated.text
    assert [item["asset_id"] for item in repeated.json()["items"]] == ids

    stream = c.assets.stream_browse
    scans = []

    def counted(*args, **kwargs):
        scans.append(1)
        return stream(*args, **kwargs)

    monkeypatch.setattr(c.assets, "stream_browse", counted)
    request = {"version": 1, "action": "OPEN", "origin": {"kind": "QUERY", **rule},
               "current_asset_id": ids[0]}
    path = "/api/browse/navigation/adjacent"
    around = api.post(path, json=request)
    assert around.status_code == 200, around.text
    assert around.json()["filmstrip"][:2] == ids
    assert around.json()["position"] == 0
    assert around.json()["next"] == ids[1]
    assert not scans

    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:id"), {"id": ids[0]}
        )
        c.store.bump(tx)
    hidden = api.post(path, json=request)
    assert hidden.json()["error"]["code"] == "NAVIGATION_CURRENT_UNAVAILABLE"
    request["current_asset_id"] = ids[1]
    fresh = api.post(path, json=request).json()
    assert fresh["position"] == 0
    assert fresh["total_count"] == home["total_count"] - 1
    assert len(scans) == 1

    # Oversized results still navigate correctly with bounded retained state.
    monkeypatch.setattr("pvi_core.workflows.tag_query_pages.MAX_CACHED_HITS", 1)
    c.tag_projection._ordered_hits.clear()
    large = api.post(path, json=request)
    assert large.status_code == 200, large.text
    assert large.json() == fresh
    assert len(scans) == 2

    with c.store.write() as tx:
        tx.connection.execute(text("UPDATE tag_source_chunks SET data_json = '{}'"))
    damaged = api.post("/api/browse/home?explanations=false", json=rule | {"limit": 2})
    assert damaged.status_code == 409, damaged.text
    assert damaged.json()["error"]["code"] == "TAG_ARTIFACT_INVALID"


def test_large_indexed_navigation_retains_exact_windows_in_one_pass(monkeypatch):
    from types import SimpleNamespace

    from pvi_core.kernel.navigation import film_window, target_position
    from pvi_core.taxonomy.candidate_counts import CandidateCounts
    from pvi_core.workflows.tag_query_pages import indexed_stream_page

    assets = [{"asset_id": str(i)} for i in range(40)]
    data = {"resolved_source_ids": [], "prediction_scope": None, "concepts": [],
            "source_views": {}, "assets": {}}
    counts = CandidateCounts(data, assets)
    index = SimpleNamespace(
        positions={row["asset_id"]: i for i, row in enumerate(assets)},
        scoped=lambda *_: counts,
    )
    monkeypatch.setattr("pvi_core.workflows.tag_query_pages.MAX_CACHED_HITS", 1)
    for position in (0, 1, 7, 20, 32, 38, 39):
        for action in ("OPEN", "REFRESH", "NEXT", "PREVIOUS", "FIRST", "LAST"):
            for filmstrip in (False, True):
                page, start, count, unknown, _, retained, selected = indexed_stream_page(
                    iter(assets), index, data, {"root": None}, "EFFECTIVE",
                    offset=0, limit=3, clamp=False, deadline=None,
                    navigation={"current_asset_id": str(position), "action": action, "filmstrip": filmstrip},
                )
                target = target_position(position, len(assets), action)
                if filmstrip:
                    offset, limit = film_window(len(assets), target)
                else:
                    offset = max(0, target - 1)
                    limit = min(len(assets), target + 2) - offset
                assert (start, selected) == (offset, target)
                assert page == assets[offset : offset + limit]
                assert (count, unknown, retained) == (len(assets), 0, None)

def test_presence_index_preserves_legacy_membership_counts_and_coverage(dual, monkeypatch):
    c, api, profiles, *_ = dual
    predict(dual)
    activate(dual)
    query = c.tag_projection.query
    endpoint = "/api/browse/home?explanations=false"
    fields = ("items", "total_count", "query_unknown_count", "source_coverage", "next_cursor")
    for selection, ids, support, scope in (
        ("ALL_ACTIVE", [], "ANY", "EFFECTIVE"),
        ("ALL_ACTIVE", [], "ALL", "PREDICTED"),
        ("FIXED_SOURCES", [profiles[0]["model_source_id"]], "ANY", "EFFECTIVE"),
    ):
        for status, presence in (
            ("has_tags", None), ("no_tags", None),
            ("ready", None), ("not_ready", None),
            ("ready", "has_tags"), ("not_ready", "no_tags"),
        ):
            for expression in ("", "raw_tag:test_shape OR NOT raw_tag:blue_sky"):
                rule = {
                    "filters": {"sort_keys": ["modified_desc"]}, "filter_query": expression,
                    "tag_status": status, "label_presence": presence,
                    "label_scope": scope, "limit": 2, "page_offset": 0,
                    "prediction_scope": {"selection": selection, "support": support, "source_ids": ids},
                }
                indexed = api.post(endpoint, json=rule)
                assert indexed.status_code == 200, indexed.text

                def materialized(*args, **kwargs):
                    return query(*args, **kwargs, read_cache={})

                with monkeypatch.context() as scoped:
                    scoped.setattr(c.tag_projection, "query", materialized)
                    legacy = api.post(endpoint, json=rule)
                assert legacy.status_code == 200, legacy.text
                assert {k: indexed.json()[k] for k in fields} == {k: legacy.json()[k] for k in fields}

def test_indexed_simple_tag_sort_matches_materialized_order(dual, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    for keys in ([], ["tags_asc"], ["tags_desc"]):
        body = {
            "filters": {"sort_keys": keys}, "order_by_tags": True,
            "filter_query": "raw_tag:test_shape", "page_offset": 0, "limit": 2,
            "prediction_scope": {"selection": "ALL_ACTIVE", "support": "ANY", "source_ids": []},
        }
        path = "/api/browse/home?explanations=false"
        indexed = api.post(path, json=body)
        assert indexed.status_code == 200, indexed.text
        c.tag_projection._ordered_hits.clear()
        c.tag_governance._home_tag_index[1]._label_order = None
        with monkeypatch.context() as scoped:
            scoped.setattr("pvi_core.workflows.browse_tag_masks.MAX_SORT_POSTINGS", 0)
            legacy = api.post(path, json=body)
        assert legacy.status_code == 200, legacy.text
        for key in ("items", "total_count", "query_unknown_count", "source_coverage", "next_cursor"):
            assert indexed.json()[key] == legacy.json()[key]
