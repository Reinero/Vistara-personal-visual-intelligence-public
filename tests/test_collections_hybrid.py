# ruff: noqa: F811
import pytest
from PIL import Image
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_tag_projection import projected, query  # noqa: F401
from test_visual_search import TestEncoder

from services.worker.main import run_worker


def definition(api, text="canonical:test_shape", ids=None):
    expr = api.post("/api/query/normalize", json={"text": text}).json()["expression"]
    return {
        "version": 1,
        "name": "合成相册",
        "query_schema_version": 2,
        "label_scope": "EFFECTIVE",
        "filter_expression": expr,
        "library_scope": {"mode": "FIXED_IDS" if ids else "ALL_ENABLED", "ids": ids or []},
        "include_hidden": False,
        "sort": "imported_desc",
    }


def create_album(case, ids=None):
    c, api, *_ = case
    c.collections.enabled = True
    d = definition(api, ids=ids)
    preview = api.post("/api/albums/preview", json={"definition": d})
    assert preview.status_code == 200, preview.text
    body = {"definition": d, "preview_token": preview.json()["preview_token"]}
    return post(api, "/api/albums", body, status=201), body


def test_album_preview_save_receipt_revision_and_metadata_without_taxonomy(projected):
    case, _ = projected
    c, api, *_ = case
    album, _ = create_album(case)
    assert api.get(f"/api/albums/{album['album_id']}/items").json()["count"] == 1
    assert api.get("/api/albums").json()["items"][0]["count"] is None
    c.tags.enabled = False
    rename = {"expected_revision": 1, "name": "改名"}
    edited = post(api, f"/api/albums/{album['album_id']}/update", rename, "rename")
    assert edited["revision"] == 2
    assert post(api, f"/api/albums/{album['album_id']}/update", rename, "rename") == edited
    post(api, f"/api/albums/{album['album_id']}/update", rename, status=409)
    assert api.get(f"/api/albums/{album['album_id']}/items").status_code == 503
    post(api, f"/api/albums/{album['album_id']}/archive", {"expected_revision": 2})
    c.tags.enabled = True
    assert api.get(f"/api/albums/{album['album_id']}/items").json()["error"]["code"] == "ALBUM_ARCHIVED"
    post(api, f"/api/albums/{album['album_id']}/restore", {"expected_revision": 3})
    assert api.get(f"/api/albums/{album['album_id']}/items").json()["count"] == 1


def test_preview_expiration_and_restart_do_not_break_saved_receipt(projected):
    case, _ = projected
    c, api, *_ = case
    c.collections.enabled = True
    d = definition(api)
    token = api.post("/api/albums/preview", json={"definition": d}).json()["preview_token"]
    body = {"definition": d, "preview_token": token}
    saved = post(api, "/api/albums", body, "create-once", status=201)
    c.albums.previews.clear()
    assert post(api, "/api/albums", body, "create-once", status=201) == saved
    post(api, "/api/albums", body, status=409)
    token = api.post("/api/albums/preview", json={"definition": d}).json()["preview_token"]
    c.albums.previews[token]["expires"] = 0
    post(api, "/api/albums", {"definition": d, "preview_token": token}, status=409)


def test_album_fixed_scope_never_broadens_and_dynamic_corrections(projected, tmp_path):
    case, concept = projected
    c, api, _, aid, *_ = case
    with c.store.read() as tx:
        library = c.assets.libraries(tx)[0]
    album, _ = create_album(case, [library["library_id"]])
    with c.store.write() as tx:
        c.workflows.set_enabled(tx, library["library_id"], False, library["revision"])
    result = api.get(f"/api/albums/{album['album_id']}/items").json()
    assert result["count"] == 0 and result["scope_status"] == "SCOPE_UNAVAILABLE"
    with c.store.write() as tx:
        lib = c.assets.library(tx, library["library_id"])
        c.workflows.set_enabled(tx, lib["library_id"], True, lib["revision"])
    post(
        api,
        "/api/tags/corrections",
        {
            "asset_id": aid,
            "target_key": {"concept_id": concept["concept_id"]},
            "action": "SUPPRESS_PREDICTION",
            "expected_target_revision": 0,
        },
    )
    assert api.get(f"/api/albums/{album['album_id']}/items").status_code == 503
    run_worker(c, once=True)
    assert api.get(f"/api/albums/{album['album_id']}/items").json()["count"] == 0


def test_explanations_only_positive_satisfied_branches_and_unknown_coverage(projected):
    case, _ = projected
    c, api, _, aid, source, *_ = case
    result = query(api, "canonical:test_shape")
    evidence = result["items"][0]["matched_evidence"]
    assert evidence[0]["origin"] == "MODEL" and evidence[0]["prediction_id"]
    negative = query(api, "NOT raw_tag:blue_sky")
    assert negative["items"][0]["matched_evidence"] == []
    assert negative["items"][0]["match_explanation"]["child"]["truth"] is False
    Image.new("RGB", (42, 42), "red").save(source / "unknown.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    run_worker(c, once=True)
    result = query(api, "NOT canonical:test_shape")
    assert result["count"] == 0 and result["coverage_summary"]["unprocessed"] == 1


def test_hybrid_without_encoder_and_filtered_visual_before_top_k(projected, tmp_path):
    import numpy as np

    case, _ = projected
    c, api, _, aid, source, *_ = case
    body = {"tag_query": "canonical:test_shape", "query_schema_version": 2, "label_scope": "EFFECTIVE"}
    result = api.post("/api/search/hybrid", json=body).json()
    assert result["results"][0]["channel_ranks"] == {"visual": None, "tags": 1}
    assert result["results"][0]["fusion_score"] == pytest.approx(1 / 61)
    for i in range(105):
        Image.new("RGB", (10, 10), (i + 1, 2, 3)).save(source / f"negative{i}.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    run_worker(c, once=True)
    assets, rev = c.search.all_assets()
    encoder = TestEncoder(tmp_path / "encoder")
    c.search.enabled = True
    c.search.factory = lambda path: encoder
    ids = [a["asset_id"] for a in assets]
    vectors = np.array([[0, 1, 0] if i == aid else [1, 0, 0] for i in ids], dtype=np.float32)
    prepared = c.search.prepare_generation(encoder, ids, vectors, rev)
    with c.store.write() as tx:
        generation = c.search.commit_generation(tx, prepared)
    c.search.activate(generation, 0)
    result = api.post(
        "/api/search/hybrid", json={**body, "text": "red", "filter_query": "canonical:test_shape", "top_k": 1}
    )
    assert result.status_code == 200, result.text
    hit = result.json()["results"][0]
    assert hit["asset_id"] == aid and hit["channel_ranks"] == {"visual": 1, "tags": 1}
    assert hit["fusion_score"] == pytest.approx(2 / 61)
    assert hit["semantic_score"] == 0
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []


def test_album_module_disabled_and_invalid_definition(projected):
    case, _ = projected
    c, api, *_ = case
    assert api.get("/api/albums").status_code == 503
    c.collections.enabled = True
    d = definition(api)
    assert api.post("/api/albums/preview", json={"definition": {**d, "top_k": 20}}).status_code == 422
    assert (
        api.post(
            "/api/albums/preview",
            json={
                "definition": {**d, "filter_expression": {"ast_version": 1, "tag_source": None, "root": None}}
            },
        ).status_code
        == 422
    )
    assert (
        api.post(
            "/api/search/hybrid", json={"filter_query": "source:pixiv", "query_schema_version": 2}
        ).status_code
        == 503
    )


def test_album_cursor_binds_revision_projection_and_definition(projected):
    case, concept = projected
    c, api, _, aid, source, *_ = case
    Image.new("RGB", (44, 44), "yellow").save(source / "second.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    run_worker(c, once=True)
    new_id = next(a["asset_id"] for a in api.get("/api/assets").json()["items"] if a["asset_id"] != aid)
    post(
        api,
        "/api/tags/corrections",
        {
            "asset_id": new_id,
            "target_key": {"concept_id": concept["concept_id"]},
            "action": "ADD_CONFIRMED",
            "expected_target_revision": 0,
        },
    )
    run_worker(c, once=True)
    album, _ = create_album(case)
    path = f"/api/albums/{album['album_id']}/items"
    first = api.get(path, params={"limit": 1}).json()
    assert first["count"] == 2 and first["next_cursor"]
    second = api.get(path, params={"limit": 1, "cursor": first["next_cursor"]}).json()
    assert first["items"][0]["asset_id"] != second["items"][0]["asset_id"]
    post(api, f"/api/albums/{album['album_id']}/update", {"expected_revision": 1, "name": "edited"})
    assert api.get(path, params={"cursor": first["next_cursor"]}).status_code == 409


def test_preview_rejects_changed_definition_or_projection(projected):
    case, _ = projected
    c, api, *_ = case
    c.collections.enabled = True
    d = definition(api)
    preview = api.post("/api/albums/preview", json={"definition": d}).json()
    post(
        api,
        "/api/albums",
        {"definition": {**d, "label_scope": "CONFIRMED"}, "preview_token": preview["preview_token"]},
        status=409,
    )
    post(
        api, "/api/tags/concepts", {"canonical_name": "later", "slug": "later", "type": "general"}, status=201
    )
    post(api, "/api/albums", {"definition": d, "preview_token": preview["preview_token"]}, status=409)


def test_backup_restore_includes_album_versions_and_pointer(projected, tmp_path):
    from pvi_core.bootstrap.container import build, maintenance
    from pvi_core.platform.config import Settings

    case, _ = projected
    c, api, *_ = case
    album, _ = create_album(case)
    op = maintenance()
    op.backup(c.store, c.settings.data_dir, tmp_path / "backup-c")
    op.restore(tmp_path / "backup-c", tmp_path / "restored-c")
    restored = build(
        Settings(data_dir=tmp_path / "restored-c", modules={"collections": True, "taxonomy": True})
    )
    with restored.store.read() as tx:
        assert restored.collections.get(tx, album["album_id"])["definition"] == album["definition"]
    assert restored.albums.items(album["album_id"])["count"] == 1
    restored.store.engine.dispose()


def test_partition_pages_are_bound_to_published_generation(projected):
    from test_auto_tags import selection

    case, _ = projected
    c, api, p, aid, *_ = case
    new = post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": p["fingerprint"],
            "vocabulary_pack_version": p["vocabulary_version"],
            "policy": {**p["policy"], "thresholds": {"general": 0}},
        },
        status=201,
    )
    chosen = selection((c, api, new, *case[3:]))
    post(
        api,
        f"/api/tags/prediction-profiles/{new['profile_id']}/activate",
        {"selection_id": chosen["selection_id"], "expected_activation_revision": 1},
        status=202,
    )
    run_worker(c, once=True)
    path = f"/api/assets/{aid}/tags"
    first = api.get(path, params={"partition": "predicted", "limit": 1}).json()
    assert first["total"] == 2 and first["next_cursor"]
    second = api.get(
        path, params={"partition": "predicted", "limit": 1, "partition_cursor": first["next_cursor"]}
    ).json()
    assert second["items"][0]["label_id"] != first["items"][0]["label_id"]
    assert (
        api.get(path, params={"partition": "confirmed", "partition_cursor": first["next_cursor"]}).status_code
        == 409
    )
    post(api, "/api/tags/projections/rebuild", {}, status=202)
    run_worker(c, once=True)
    assert (
        api.get(path, params={"partition": "predicted", "partition_cursor": first["next_cursor"]}).status_code
        == 409
    )


def test_hybrid_rejects_context_changed_during_scoring(projected, monkeypatch):
    case, _ = projected
    c, api, *_ = case

    def changed(*args, **kwargs):
        with c.store.write() as tx:
            c.store.bump(tx, "taxonomy")
        return {"results": [], "catalog_revision": 0, "generation_id": None, "warnings": []}

    monkeypatch.setattr(c.search, "query", changed)
    response = api.post(
        "/api/search/hybrid",
        json={"text": "synthetic", "filter_query": "canonical:test_shape", "query_schema_version": 2},
    )
    assert response.status_code == 409


def test_album_receipt_cannot_bypass_disabled_module(projected):
    case, _ = projected
    c, api, *_ = case
    c.collections.enabled = True
    d = definition(api)
    preview = api.post("/api/albums/preview", json={"definition": d}).json()
    body = {"definition": d, "preview_token": preview["preview_token"]}
    post(api, "/api/albums", body, "module-bound", 201)
    c.collections.enabled = False
    post(api, "/api/albums", body, "module-bound", 503)
    response = api.post(
        "/api/operations/resolve",
        json={"method": "POST", "path": "/api/albums", "idempotency_key": "module-bound"},
    )
    assert response.status_code == 503


@pytest.mark.parametrize("endpoint", ["tags", "preview", "gallery"])
def test_shared_tag_endpoints_recheck_new_read_snapshot(projected, monkeypatch, endpoint):
    case, _ = projected
    c, api, *_ = case
    original = c.evaluation_workflows.record_development_searches

    def race(texts):
        original(texts)
        with c.store.write() as tx:
            c.store.bump(tx, "taxonomy")

    monkeypatch.setattr(c.evaluation_workflows, "record_development_searches", race)
    if endpoint == "gallery":
        response = api.get(
            "/api/assets", params={"filter_query": "canonical:test_shape", "query_schema_version": 2}
        )
    else:
        response = api.post(
            "/api/search/tags" if endpoint == "tags" else "/api/query/preview",
            json={
                "tag_query" if endpoint == "tags" else "text": "canonical:test_shape",
                "query_schema_version": 2,
            },
        )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "QUERY_CONTEXT_CHANGED"
