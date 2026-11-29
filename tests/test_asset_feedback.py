from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_source_sets_d2 import activate, dual, predict  # noqa: F401

from pvi_core.bootstrap.container import build
from pvi_core.platform.adapters.maintenance import backup, restore


def test_feedback_survives_republication_and_legacy_organization_edits(dual, tmp_path):  # noqa: F811
    c, api, _, assets, *_ = dual
    aid = assets[0]
    organization = f"/api/assets/{aid}/organization"
    feedback = f"/api/assets/{aid}/feedback"
    initial = {"asset_id": aid, "revision": 0, "rating": None, "favorite": False}
    assert api.get(feedback).json() == initial
    post(api, organization, {"expected_revision": 0, "favorite": False, "note": "legacy note"})
    predict(dual)
    activate(dual)

    request = {"expected_revision": 1, "rating": 4}
    rated = post(api, feedback, request, "rating-4")
    assert rated == initial | {"revision": 2, "rating": 4}
    assert post(api, feedback, request, "rating-4") == rated
    for bad in (0, 6, True, "4"):
        post(api, feedback, {"expected_revision": 2, "rating": bad}, status=422)
    post(api, feedback, {"expected_revision": 2, "favorite": None}, status=422)
    post(api, feedback, {"expected_revision": 1, "favorite": True}, status=409)
    favorite = post(api, feedback, {"expected_revision": 2, "favorite": True})
    assert favorite == rated | {"revision": 3, "favorite": True}
    activate(dual)
    assert api.get(feedback).json() == favorite
    package, data_dir = tmp_path / "rated-backup", tmp_path / "rated-restored"
    backup(c.store, c.settings.data_dir, package)
    restore(package, data_dir)
    restored = build(c.settings.model_copy(update={"data_dir": data_dir}))
    try:
        with restored.store.read() as tx:
            current = restored.assets.organization(tx, aid)
            assert current["rating"] == 4 and current["favorite"] and current["note"] == "legacy note"
    finally:
        restored.store.engine.dispose()

    old = post(api, organization, {"expected_revision": 3, "favorite": True, "note": "edited note"})
    assert old["rating"] == 4
    one = post(api, feedback, {"expected_revision": 4, "rating": 1})
    assert one["rating"] == 1 and one["favorite"]
    cleared = post(api, feedback, {"expected_revision": 5, "rating": None})
    assert cleared["rating"] is None and cleared["favorite"]
    current = api.get(organization).json()
    assert current["note"] == "edited note"
    undone = post(api, organization + "/undo", {"expected_revision": 6, "event_id": current["event_id"]})
    assert undone["rating"] == 1 and undone["favorite"]
    unfavorite = post(api, feedback, {"expected_revision": 7, "favorite": False})
    assert unfavorite["rating"] == 1 and not unfavorite["favorite"]


def test_personal_library_uses_field_transitions_and_stable_order(dual, monkeypatch):  # noqa: F811
    _, api, _, ids, *_ = dual
    a, b, *_ = ids
    base = "/api/browse/personal"

    def feedback(aid):
        return f"/api/assets/{aid}/feedback"

    post(api, feedback(a), {"expected_revision": 0, "rating": 3, "favorite": True})
    post(api, feedback(b), {"expected_revision": 0, "rating": 4})
    favorite_time = api.get(base).json()["items"][0]["favorite_at"]
    post(api, feedback(a), {"expected_revision": 1, "rating": 5})
    assert api.get(base).json()["items"][0]["favorite_at"] == favorite_time

    rated = api.get(base, params={"view": "rated", "sort": "highest"}).json()
    assert [(item["asset_id"], item["rating"]) for item in rated["items"]] == [(a, 5), (b, 4)]
    ordering = {"area": "mine", "view": "rated",
                "filters": {"sort_keys": ["rating_asc"], "group_by": "format"}}
    sorted_ratings = api.post("/api/browse/gallery-scope", json=ordering)
    assert sorted_ratings.status_code == 200, sorted_ratings.text
    assert [(row["asset_id"], row["rating"], row["group_label"]) for row in sorted_ratings.json()["items"]] == [
        (b, 4, "PNG"), (a, 5, "PNG")
    ]
    film = api.post("/api/browse/gallery-scope", json=ordering | {"anchor": a})
    assert film.json()["filmstrip"] == [b, a]
    ordered_history = api.post("/api/browse/gallery-scope", json=ordering | {"view": "history"}).json()
    assert [row["asset_id"] for row in ordered_history["items"]] == [b, a, a]
    assert len({row["event_id"] for row in ordered_history["items"]}) == 3
    assert [
        item["asset_id"] for item in api.get(base, params={"view": "rated", "rating": 4}).json()["items"]
    ] == [b]
    rated_time = rated["items"][0]["rated_at"]
    post(
        api,
        f"/api/assets/{a}/organization",
        {"expected_revision": 2, "favorite": True, "note": "same rating"},
    )
    assert (
        api.get(base, params={"view": "rated", "sort": "highest"}).json()["items"][0]["rated_at"]
        == rated_time
    )

    first = api.get(base, params={"view": "history", "limit": 1}).json()
    assert first["items"][0]["previous_rating"] == 3 and first["items"][0]["rating"] == 5
    post(api, feedback(a), {"expected_revision": 3, "rating": None})
    assert api.get(base, params={"view": "history", "cursor": first["next_cursor"]}).status_code == 409
    history = api.get(base, params={"view": "history", "rating": 5}).json()
    assert [(row["previous_rating"], row["rating"]) for row in history["items"]] == [(5, None), (3, 5)]
    assert api.get(base).json()["items"][0]["asset_id"] == a
    post(api, feedback(a), {"expected_revision": 4, "favorite": False})
    assert api.get(base).json()["items"] == []
    assert api.get(base, params={"view": "history", "rating": 5}).json()["items"] == history["items"]

    # Equal scores use rating time and then asset ID, without borrowing any
    # timestamp from an unrelated organization event.
    later = "2026-11-25T12:00:00.123456+00:00"
    monkeypatch.setattr("pvi_core.assets.adapters.organization.now", lambda: later)
    for aid in ids[2:]:
        post(api, feedback(aid), {"expected_revision": 0, "rating": 4})
    ties = api.get(base, params={"view": "rated", "sort": "lowest", "rating": 4}).json()
    added = [row["asset_id"] for row in ties["items"] if row["rated_at"] == later]
    assert added == sorted(ids[2:])
    assert [
        row["asset_id"]
        for row in api.get(
            base, params={"view": "history", "start": later, "before": "2026-11-25T12:00:00.123457+00:00"}
        ).json()["items"]
    ] == sorted(ids[2:])

    library_id = api.get("/api/libraries").json()["items"][0]["library_id"]
    result = api.post("/api/browse/query", json={"filters": {"library_ids": [library_id]}}).json()
    imported = result["items"][0]["imported_at"]
    assert (
        api.post("/api/browse/query", json={"filters": {"imported_unknown": True}}).json()["total_count"] == 0
    )
    inside = api.post("/api/browse/query", json={"filters": {"imported_from": imported}}).json()
    outside = api.post("/api/browse/query", json={"filters": {"imported_before": imported}}).json()
    assert {item["asset_id"] for item in inside["items"] + outside["items"]} == set(ids)

    def clauses(*items):
        result = post(api, "/api/browse/query", {"filters": {"catalog_clauses": list(items)}})
        return {item["asset_id"] for item in result["items"]}

    assert clauses({"field": "score", "value": ">=4"}) == set(ids[1:])
    assert clauses({"field": "score", "value": "4", "exclude": True}) == {a}
    assert clauses({"field": "favorite", "value": "yes", "exclude": True}) == set(ids)
    file = result["items"][0]
    assert file["asset_id"] not in clauses(
        {
            "field": "name",
            "value": file["display_name"],
            "exclude": True,
        }
    )
