# ruff: noqa: F811
"""D3 uses only isolated synthetic sources, assets and publications."""

import json

import pytest
from test_annotations_api import post
from test_auto_tags import queue, tagged  # noqa: F401
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401
from test_tag_projection import projected  # noqa: F401

from pvi_core.taxonomy.multi_source_query import aggregate, prepare
from pvi_core.taxonomy.query_language import parse


def scope(ids=None, support="ANY"):
    return dict(selection="FIXED_SOURCES" if ids else "ALL_ACTIVE", source_ids=ids or [], support=support)


def search(api, text="raw_tag:test_shape", prediction=None, label="PREDICTED", **extra):
    payload = dict(
        tag_query=text,
        query_schema_version=3,
        label_scope=label,
        prediction_scope=prediction if prediction is not None else scope(),
        **extra,
    )
    if label == "CONFIRMED":
        payload["prediction_scope"] = None
    response = api.post("/api/search/tags", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "a,b,any_value,all_value",
    [
        (True, True, True, True),
        (True, False, True, False),
        (True, None, True, None),
        (False, False, False, False),
        (False, None, None, False),
        (None, None, None, None),
    ],
)
def test_kleene_source_truth_matrix(a, b, any_value, all_value):
    for values in ([a, b], [b, a]):
        assert aggregate(values, "ANY") is any_value
        assert aggregate(values, "ALL") is all_value


def test_dual_queries_suggestions_preview_gallery_hybrid_agree(dual):
    c, api, ps, ids, *_ = dual
    predict(dual)
    activate(dual)
    result = search(api, prediction=scope(support="ALL"))
    assert result["count"] == 4 and result["query_unknown_count"] == 0
    assert result["source_coverage"]["total_pairs"] == result["source_coverage"]["ready_pairs"] == 8
    assert {e["source_id"] for e in result["items"][0]["matched_evidence"]} == {
        p["model_source_id"] for p in ps
    }
    assert result["items"][0]["match_explanation"]["support_denominator"] == 2
    assert search(api, "NOT raw_tag:test_shape")["count"] == 0
    assert search(api, "NOT raw_tag:blue_sky")["count"] == 4
    exclusions = search(api, "raw_tag:test_shape AND NOT raw_tag:blue_sky")
    assert exclusions["count"] == 4 and exclusions["query_unknown_count"] == 0
    for item in exclusions["items"]:
        negative = next(node for node in item["match_explanation"]["children"] if node["kind"] == "not")
        assert negative["truth"] is True and negative["child"]["truth"] is False
        assert negative["child"]["source_truths"] == {p["model_source_id"]: False for p in ps}
        assert {e["raw_tag"] for e in item["matched_evidence"]} == {"test_shape"}
    body = dict(query_schema_version=3, label_scope="PREDICTED", prediction_scope=scope(support="ALL"))
    preview = api.post("/api/query/preview", json=dict(text="raw_tag:test_shape", **body))
    assert preview.status_code == 200 and preview.json()["count"] == 4
    suggestions = api.post("/api/query/suggestions", json=dict(field="raw_tag", q="test_shape", **body))
    assert suggestions.status_code == 200, suggestions.text
    assert suggestions.json()["items"][0]["match_count"] == 4
    gallery = api.get(
        "/api/assets",
        params=dict(
            filter_query="raw_tag:test_shape",
            **{**body, "prediction_scope": json.dumps(body["prediction_scope"])},
        ),
    )
    assert gallery.status_code == 200 and gallery.json()["count"] == 4
    hybrid = api.post(
        "/api/search/hybrid",
        json=dict(tag_query="raw_tag:test_shape", filter_query="NOT raw_tag:blue_sky", **body),
    )
    assert hybrid.status_code == 200, hybrid.text
    assert len(hybrid.json()["results"]) == 4
    assert hybrid.json()["source_coverage"]["ready_pairs"] == 8
    assert all(r["channel_ranks"]["tags"] == 1 for r in hybrid.json()["results"])
    assert (
        search(api, prediction=scope([ps[0]["model_source_id"]], "ALL"))["prediction_scope"]["support"]
        == "ANY"
    )


def test_home_tag_filters_intersect_person_and_file_properties(dual):
    from sqlalchemy import text
    from array import array
    c, api, profiles, ids, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        aid = ids[0]
        ident = aid+"-1"
        tx.connection.execute(text("INSERT INTO people_scans VALUES(:a,'test')"), {"a":aid})
        tx.connection.execute(text("INSERT INTO people_faces VALUES(0,:i,:a,'[]',X'00',X'00')"), {"i":ident,"a":aid})
        tx.connection.execute(text("UPDATE people_index SET revision=1,distances=:d,density='[-1]'"),
                              {"d":array("f",[0]).tobytes()})
    rule=dict(query_schema_version=3, prediction_scope=scope(), tag_status="has_tags", filter_query="raw_tag:test_shape",
              filters={"people_group":"t0","people_version":api.get("/api/people").json()["version"],"min_width":1})
    assert [a["asset_id"] for a in post(api,"/api/browse/query",rule)["items"]]==[aid]
    people = {"area": "people", "filters": {}, "filter_query": "raw_tag:test_shape",
              "prediction_scope": scope(), "label_scope": "PREDICTED"}
    assert [row["asset_id"] for row in post(api, "/api/browse/gallery-scope", people)["items"]] == [aid]
    assert post(api, "/api/browse/gallery-scope", people | {"match_assets": [aid]}) == {"assets": [aid]}
    miss = people | {"filter_query": "raw_tag:blue_sky"}
    assert post(api, "/api/browse/gallery-scope", miss | {"match_assets": [aid]}) == {"assets": []}
    assert not post(api,"/api/browse/query",rule | {"tag_status":"no_tags"})["items"]
    assert not post(api,"/api/browse/query",rule | {"tag_status":"ready","label_presence":"no_tags"})["items"]
    assert not post(api,"/api/browse/query",rule | {"filters":rule["filters"] | {"min_width":100000}})["items"]


def test_browse_detail_reads_only_the_pinned_published_tags(dual):
    _, api, profiles, ids, *_ = dual
    predict(dual)
    activate(dual)
    query = search(api)
    aid = query["items"][0]["asset_id"]
    assert aid in ids
    url = f"/api/browse/assets/{aid}/published-tags"
    projection = query["projection_version"]
    sources = {profile["model_source_id"] for profile in profiles}
    response = api.get(url, params={"projection_id": projection})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["asset_id"] == aid and body["source_set_id"] == query["source_set_id"]
    assert {row["source_id"] for row in body["sources"]} == sources
    assert {row["coverage"] for row in body["sources"]} == {"READY"}
    assert all(any(tag["raw_tag"] == "test_shape" for tag in row["tags"]) for row in body["sources"])
    fixed = next(iter(sources))
    filtered = api.get(url, params={"projection_id": projection, "source_id": fixed}).json()
    assert [row["source_id"] for row in filtered["sources"]] == [fixed]
    assert api.get(url, params={"projection_id": "stale"}).status_code == 409


def test_browse_tag_index_counts_visible_assets_once_across_sources(dual):
    _, api, _, _, *_ = dual
    predict(dual)
    activate(dual)
    published = search(api)
    params = {"projection_id": published["projection_version"], "q": "test_shap"}
    url = "/api/browse/tag-index"
    response = api.get(url, params=params)
    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["raw_tag"] == item["value"] == "test_shape"
    assert item["field"] == "raw_tag" and item["name"] == "" and item["aliases"] == []
    assert item["count"] == published["count"] == 4
    assert item["unknown"] == 0 and len(item["source_ids"]) == 2
    assert item["match_kind"] == "prefix"
    assert response.json()["common_unknown"] == 0
    for word, kind in [("TEST_SHAPE", "exact"), ("shape", "other")]:
        matches = api.get(url, params={**params, "q": word}).json()["items"]
        assert matches[0]["match_kind"] == kind
    assert api.get(url, params={**params, "cursor": "stale:1"}).status_code == 409
    aid = published["items"][0]["asset_id"]
    detail = api.get(url, params={**params, "asset_id": aid}).json()
    assert detail["items"][0]["count"] == 4


def test_browse_tag_index_removes_retracted_alias(projected):
    case, concept = projected
    c, api, profile, aid, *_ = case
    sid = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            members=[dict(source_id=profile["model_source_id"], profile_id=profile["profile_id"])],
            conflict_groups=[],
        ),
        status=200,
    )["source_set_id"]
    activate((c, api, [profile], [aid], sid))
    alias = {"alias": "侧栏试验别名", "concept_id": concept["concept_id"]}
    preview = api.post("/api/tags/user-aliases/preview", json=alias).json()
    saved = post(
        api,
        "/api/tags/user-aliases",
        alias
        | {
            "expected_revision": preview["revision"],
            "expected_taxonomy_revision": preview["taxonomy_revision"],
        },
        status=201,
    )
    projection = search(api)["projection_version"]
    params = {"projection_id": projection, "q": alias["alias"]}
    result = api.get("/api/browse/tag-index", params=params).json()
    assert result["items"][0]["aliases"] and alias["alias"] in result["items"][0]["aliases"]
    assert result["items"][0]["match_kind"] == "exact"
    post(
        api,
        f"/api/tags/user-aliases/{saved['record']['alias_id']}/retract",
        {
            "expected_revision": saved["revision"],
            "expected_taxonomy_revision": saved["taxonomy_revision"],
        },
    )
    after = api.get("/api/browse/tag-index", params=params).json()
    assert after["items"] == [] and after["alias_revision"] > result["alias_revision"]


def test_missing_source_never_matches_negative_and_does_not_shrink_all(dual):
    c, api, ps, ids, *_ = dual
    queue((c, api, ps[0], ids[0]))
    drain(c)
    activate(dual, partial=True)
    any_result = search(api)
    assert any_result["count"] == 1 and any_result["unknown_count"] == 3
    all_result = search(api, prediction=scope(support="ALL"))
    assert all_result["count"] == 0 and all_result["unknown_count"] == 4
    negative = search(api, "NOT raw_tag:test_shape")
    assert negative["count"] == 0 and negative["unknown_count"] == 3
    no_detection_with_unknown_source = search(api, "raw_tag:test_shape AND NOT raw_tag:blue_sky")
    assert no_detection_with_unknown_source["count"] == 0
    assert no_detection_with_unknown_source["query_unknown_count"] == 4
    other_branch_matches = search(api, "raw_tag:test_shape OR NOT raw_tag:blue_sky")
    assert other_branch_matches["count"] == 1 and other_branch_matches["query_unknown_count"] == 3
    proof = other_branch_matches["items"][0]["match_explanation"]
    assert proof["truth"] is True
    assert next(node for node in proof["children"] if node["kind"] == "not")["truth"] is None
    assert search(api, "NOT raw_tag:outside_vocabulary")["unknown_count"] == 4
    result = search(api, "raw_tag:test_shape OR NOT user:hidden", prediction=scope(support="ALL"))
    assert result["count"] == 4
    rule = {
        "filter_query": "",
        "query_schema_version": 3,
        "prediction_scope": scope(),
        "tag_status": "ready",
    }
    ready = post(api, "/api/browse/query", rule)
    assert [row["asset_id"] for row in ready["items"]] == [ids[0]]
    not_ready = post(api, "/api/browse/query", rule | {"tag_status": "not_ready"})
    assert {row["asset_id"] for row in not_ready["items"]} == set(ids[1:])
    nav = post(
        api,
        "/api/browse/navigation",
        {
            "origin": rule
            | {"kind": "QUERY", "filters": {}, "expected_projection_id": ready["projection_version"]},
            "version": 1,
            "action": "OPEN",
            "current_asset_id": ids[0],
        },
    )
    assert nav["current"]["asset_id"] == ids[0] and nav["total_count"] == 1


@pytest.mark.parametrize(
    "prediction",
    [
        None,
        {},
        {"selection": "ALL_ACTIVE", "source_ids": ["bad"], "support": "ANY"},
        {"selection": "FIXED_SOURCES", "source_ids": [], "support": "ANY"},
        {"selection": "ALL_ACTIVE", "source_ids": [], "support": "MEAN"},
        {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY", "unexpected": True},
    ],
)
def test_scope_requires_explicit_valid_dto(dual, prediction):
    _, api, *_ = dual
    r = api.post(
        "/api/query/normalize",
        json=dict(
            text="raw_tag:test_shape",
            query_schema_version=3,
            label_scope="PREDICTED",
            prediction_scope=prediction,
        ),
    )
    assert r.status_code == 422


def test_scope_unknown_unpublished_revoked_and_metadata_only(dual):
    _, api, ps, *_ = dual
    payload = dict(tag_query="raw_tag:test_shape", query_schema_version=3, label_scope="PREDICTED")
    r = api.post("/api/search/tags", json={**payload, "prediction_scope": scope(["missing"])})
    assert r.status_code == 400 and r.json()["error"]["code"] == "UNKNOWN_MODEL_SOURCE"
    r = api.post("/api/search/tags", json={**payload, "prediction_scope": scope()})
    assert r.status_code == 503 and r.json()["error"]["code"] == "SOURCE_SET_NOT_ACTIVE"
    assert search(api, "NOT user:hidden")["count"] == 4
    predict(dual)
    activate(dual)
    sid = ps[0]["model_source_id"]
    post(api, f"/api/tags/model-sources/{sid}/state", dict(state="REVOKED", expected_revision=1))
    r = api.post("/api/search/tags", json={**payload, "prediction_scope": scope([sid])})
    assert r.status_code == 409 and r.json()["error"]["code"] == "SOURCE_SCOPE_UNAVAILABLE"
    assert search(api, "NOT user:hidden")["count"] == 4


def test_cursor_binds_prediction_scope_and_registry(dual):
    _, api, ps, *_ = dual
    predict(dual)
    activate(dual)
    result = search(api, top_k=1)
    for prediction in (scope(support="ALL"), scope([ps[0]["model_source_id"]])):
        r = api.post(
            "/api/search/tags",
            json=dict(
                tag_query="raw_tag:test_shape",
                query_schema_version=3,
                label_scope="PREDICTED",
                prediction_scope=prediction,
                cursor=result["next_cursor"],
                top_k=1,
            ),
        )
        assert r.status_code == 409 and r.json()["error"]["code"] == "CURSOR_STALE"


def album_definition(api, prediction):
    expression = api.post("/api/query/normalize", json={"text": "raw_tag:test_shape"}).json()["expression"]
    return dict(
        version=2,
        name="dual synthetic",
        query_schema_version=3,
        label_scope="PREDICTED",
        prediction_scope=prediction,
        filter_expression=expression,
        library_scope=dict(mode="ALL_ENABLED", ids=[]),
        include_hidden=False,
        sort="imported_desc",
    )


def test_album_v2_receipt_stale_preview_source_loss_and_metadata(dual):
    c, api, ps, *_ = dual
    c.collections.enabled = True
    predict(dual)
    activate(dual)
    definition = album_definition(api, scope([ps[0]["model_source_id"]]))
    preview = api.post("/api/albums/preview", json={"definition": definition})
    assert preview.status_code == 200, preview.text
    body = dict(definition=definition, preview_token=preview.json()["preview_token"])
    album = post(api, "/api/albums", body, "album-once", 201)
    c.albums.previews.clear()
    assert post(api, "/api/albums", body, "album-once", 201) == album
    assert api.get(f"/api/albums/{album['album_id']}/items").json()["count"] == 4
    post(
        api,
        f"/api/tags/model-sources/{ps[0]['model_source_id']}/state",
        dict(state="REVOKED", expected_revision=1),
    )
    r = api.get(f"/api/albums/{album['album_id']}/items")
    assert r.status_code == 409 and r.json()["error"]["code"] == "SOURCE_SCOPE_UNAVAILABLE"
    assert not api.get(f"/api/albums/{album['album_id']}").json()["execution_available"]
    post(
        api,
        f"/api/albums/{album['album_id']}/update",
        dict(name="metadata still editable", expected_revision=1),
    )


def test_per_atom_union_not_whole_expression_voting(dual):
    c, *_ = dual
    header = c.tag_governance.compile(
        dict(
            profile=None,
            model=None,
            vocabulary=None,
            assets=[{"asset_id": "a"}],
            corrections=[],
            concepts=[],
            prediction_revision=0,
        ),
        {},
    )
    views = {}
    for sid, label in (("s1", "A"), ("s2", "B")):
        row = {
            **header["assets"]["a"],
            "ready": True,
            "predicted": [dict(raw_tag=label, category="general", concept_id=None)],
        }
        views[sid] = {
            **header,
            "assets": {"a": row},
            "known_raw": ["A", "B"],
            "labels": [],
            "namespace": "test",
        }
    data = prepare({**header, "source_views": views}, ["s1", "s2"], scope())
    assert (
        c.tag_governance.match(data, {"asset_id": "a"}, parse("raw_tag:A AND raw_tag:B"), "PREDICTED") is True
    )
    data["prediction_scope"] = scope(support="ALL")
    assert (
        c.tag_governance.match(data, {"asset_id": "a"}, parse("raw_tag:A OR raw_tag:B"), "PREDICTED") is False
    )
