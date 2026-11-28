"""Bounded hot-path checks using a real two-source publication."""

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
    first = api.get(endpoint, params=params)
    assert first.status_code == 200
    assert first.json()["items"][0]["count"] == 4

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
