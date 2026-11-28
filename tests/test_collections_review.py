# ruff: noqa: F811
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_collections_hybrid import create_album, definition
from test_tag_projection import projected  # noqa: F401

from pvi_core.kernel.tag_types import canonical
from pvi_core.taxonomy.explanation import explain


def test_blank_semantic_channel_does_not_load_encoder(projected):
    case, _ = projected
    _, api, _, aid, *_ = case
    result = api.post(
        "/api/search/hybrid",
        json={
            "text": " \t ",
            "tag_query": "canonical:test_shape",
            "query_schema_version": 2,
            "label_scope": "EFFECTIVE",
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["results"][0]["asset_id"] == aid
    assert result.json()["results"][0]["channel_ranks"] == {"visual": None, "tags": 1}


def test_album_list_cursor_cannot_cross_state(projected):
    case, _ = projected
    _, api, *_ = case
    first, _ = create_album(case)
    create_album(case)
    archived, _ = create_album(case)
    post(api, f"/api/albums/{archived['album_id']}/archive", {"expected_revision": 1})
    page = api.get("/api/albums", params={"limit": 1}).json()
    assert page["next_cursor"] and first["album_id"]
    result = api.get("/api/albums", params={"state": "ARCHIVED", "cursor": page["next_cursor"]})
    assert result.status_code == 409
    assert result.json()["error"]["code"] == "CURSOR_STALE"


def test_preview_rechecks_versions_after_exposure(projected, monkeypatch):
    case, _ = projected
    c, api, *_ = case
    c.collections.enabled = True

    def exposure(_):
        with c.store.write() as tx:
            c.store.bump(tx, "catalog")

    monkeypatch.setattr(c.albums, "exposure", exposure)
    response = api.post("/api/albums/preview", json={"definition": definition(api)})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "QUERY_CONTEXT_CHANGED"
    assert not c.albums.previews


def test_hidden_metadata_does_not_claim_unrelated_concept_evidence(projected):
    case, _ = projected
    c, _, _, aid, *_ = case
    target = canonical({"concept_id": "hidden-concept"})
    data = {
        "concepts": [{"slug": "hidden", "concept_id": "hidden-concept"}],
        "known_raw": [],
        "known_concepts": [],
        "labels": [],
        "namespace": "test",
        "assets": {
            aid: {
                "ready": True,
                "confirmed": [target],
                "confirmed_events": {target: ["event"]},
                "predicted": [{"concept_id": "hidden-concept", "raw_tag": "hidden", "score": 1}],
            }
        },
    }
    expression = {"root": {"kind": "predicate", "field": "user", "value": "hidden"}}
    result = explain(c.tag_governance, data, {"asset_id": aid, "hidden": True}, expression, "EFFECTIVE")
    assert result["match_explanation"]["truth"] is True
    assert result["matched_evidence"] == []


def test_hybrid_tag_channel_cannot_reintroduce_excluded_reference(projected, monkeypatch):
    case, _ = projected
    c, api, _, aid, *_ = case
    with c.store.read() as tx:
        revision = c.store.revision(tx)
    monkeypatch.setattr(c.store, "active", lambda tx: {"artifact_id": "synthetic"})
    monkeypatch.setattr(
        c.search,
        "query",
        lambda *args, **kwargs: {
            "results": [],
            "catalog_revision": revision,
            "generation_id": "synthetic",
            "encoder_fingerprint": "synthetic",
            "warnings": [],
        },
    )
    body = {
        "asset_id": aid,
        "tag_query": "canonical:test_shape",
        "query_schema_version": 2,
        "label_scope": "EFFECTIVE",
    }
    excluded = api.post("/api/search/hybrid", json=body)
    assert excluded.status_code == 200, excluded.text
    assert excluded.json()["results"] == []
    included = api.post("/api/search/hybrid", json={**body, "exclude_self": False})
    assert included.status_code == 200, included.text
    assert included.json()["results"][0]["asset_id"] == aid


def test_album_persists_resolved_ids_without_leaking_private_definition_fields(projected):
    case, concept = projected
    _, api, *_ = case
    album, _ = create_album(case)
    assert album["resolved_concept_ids"] == [concept["concept_id"]]
    assert "_resolved_concept_ids" not in album["definition"]
    renamed = post(
        api, f"/api/albums/{album['album_id']}/update", {"name": "保留引用", "expected_revision": 1}
    )
    assert renamed["resolved_concept_ids"] == album["resolved_concept_ids"]
    # A public definition remains valid as an edit/preview payload.
    preview = api.post("/api/albums/preview", json={"definition": renamed["definition"]})
    assert preview.status_code == 200, preview.text


def test_album_preview_timeout_is_unknown_and_still_version_bound(projected, monkeypatch):
    from pvi_core.kernel.types import PVIError

    case, _ = projected
    c, api, *_ = case
    c.collections.enabled = True
    original = c.albums.execute

    def timeout(*args, **kwargs):
        assert kwargs["deadline"] is not None
        raise PVIError("COUNT_BUDGET_EXCEEDED", "synthetic timeout", 409)

    monkeypatch.setattr(c.albums, "execute", timeout)
    d = definition(api)
    response = api.post("/api/albums/preview", json={"definition": d})
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["count"] is None and preview["unknown_count"] is None
    assert preview["count_status"] == "UNAVAILABLE"
    album = post(api, "/api/albums", {"definition": d, "preview_token": preview["preview_token"]}, status=201)
    monkeypatch.setattr(c.albums, "execute", original)
    assert api.get(f"/api/albums/{album['album_id']}/items").json()["count"] == 1
    with c.store.write() as tx:
        c.store.bump(tx, "catalog")
    post(api, "/api/albums", {"definition": d, "preview_token": preview["preview_token"]}, status=409)


def test_human_evidence_exposes_name_from_same_projection(projected):
    case, _ = projected
    c, _, _, aid, *_ = case
    target = canonical({"concept_id": "named-concept"})
    data = {
        "concepts": [{"slug": "named", "concept_id": "named-concept", "display_name": "有名标签"}],
        "known_raw": [],
        "known_concepts": [],
        "labels": [],
        "namespace": "test",
        "assets": {
            aid: {
                "ready": True,
                "confirmed": [target],
                "confirmed_events": {target: ["event"]},
                "predicted": [],
            }
        },
    }
    expression = {"root": {"kind": "predicate", "field": "canonical", "value": "named"}}
    result = explain(c.tag_governance, data, {"asset_id": aid, "hidden": False}, expression, "CONFIRMED")
    assert result["matched_evidence"][0]["display_name"] == "有名标签"
    assert result["matched_evidence"][0]["concept_slug"] == "named"
    assert result["matched_evidence"][0]["event_ids"] == ["event"]
