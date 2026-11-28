# ruff: noqa: F811
import json

import pytest
from sqlalchemy import text
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_multi_source_queries_d3 import album_definition, scope, search
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401

from pvi_core.kernel.tag_types import canonical, checksum


def test_v3_does_not_return_false_legacy_coverage(dual):
    _, api, *_ = dual
    predict(dual)
    activate(dual)
    result = search(api)
    assert result["source_coverage"]["ready_pairs"] == 8
    assert result["coverage_summary"] is None
    assert result["coverage_summary_reason"] == "USE_SOURCE_COVERAGE"


def test_explicit_raw_suppression_overrides_unknown_conflict(dual):
    c, api, profiles, ids, *_ = dual
    predict(dual)
    base = profiles[0]
    profile = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=base["fingerprint"],
            vocabulary_pack_version=base["vocabulary_version"],
            policy=dict(
                thresholds={"general": 0.1},
                enabled_categories=["general"],
                mutual_exclusions=[["0", "1"]],
                margin=1,
            ),
        ),
        status=201,
    )
    target = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            conflict_groups=[],
            members=[dict(source_id=profile["model_source_id"], profile_id=profile["profile_id"])],
        ),
        status=201,
    )
    activate(dual, target["source_set_id"])
    assert search(api, "NOT raw_tag:test_shape")["unknown_count"] == 4
    post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=ids[0],
            target_key=dict(namespace="synthetic", raw_category="general", raw_tag="test_shape"),
            action="SUPPRESS_PREDICTION",
            expected_target_revision=0,
        ),
    )
    drain(c)
    result = search(api, "NOT raw_tag:test_shape")
    assert result["count"] == 1 and result["unknown_count"] == 3
    assert search(api, "NOT raw_tag:blue_sky")["unknown_count"] == 4


@pytest.mark.parametrize(
    "malformed", [dict(selection="FIXED_SOURCES", source_ids="bad", support="ANY"), None]
)
def test_invalid_saved_v2_scope_has_repairable_query_invalid_error(dual, malformed):
    c, api, *_ = dual
    c.collections.enabled = True
    predict(dual)
    activate(dual)
    definition = album_definition(api, scope())
    token = api.post("/api/albums/preview", json={"definition": definition}).json()["preview_token"]
    album = post(api, "/api/albums", dict(definition=definition, preview_token=token), status=201)
    with c.store.write() as tx:
        row = tx.connection.execute(
            text("SELECT definition_json FROM albums WHERE album_id=:id"), {"id": album["album_id"]}
        ).scalar_one()
        value = json.loads(row)
        value["prediction_scope"] = malformed
        tx.connection.execute(
            text("UPDATE albums SET definition_json=:data,checksum=:hash WHERE album_id=:id"),
            dict(data=canonical(value), hash=checksum(value), id=album["album_id"]),
        )
    path = f"/api/albums/{album['album_id']}"
    assert api.get(path).json()["reason_code"] == "QUERY_INVALID"
    result = api.get(path + "/items")
    assert result.status_code == 409 and result.json()["error"]["code"] == "QUERY_INVALID"
    post(api, path + "/update", dict(name="recover metadata", expected_revision=1))


def test_model_vocabulary_is_not_rescanned_for_every_asset(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.read() as tx:
        _, data, _ = c.tag_projection.query_data(tx, 3, "PREDICTED", scope())
        assets = c.assets.list_assets(tx, [], False, "imported_desc", None, 200)["items"]

    class CountedLabels(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    for source in data["source_views"].values():
        source["labels"] = CountedLabels(source["labels"])
    context = c.tag_governance.match_context(data)
    for _ in range(10):
        for asset in assets:
            assert (
                c.tag_governance.match(
                    data,
                    asset,
                    {"root": dict(kind="predicate", field="raw_tag", value="blue_sky")},
                    "PREDICTED",
                    context,
                )
                is False
            )
    assert all(source["labels"].scans <= 2 for source in data["source_views"].values())


def test_global_concept_suppression_applies_to_mapped_raw_without_output(dual):
    c, api, profiles, ids, *_ = dual
    concept = post(
        api,
        "/api/tags/concepts",
        dict(canonical_name="Mapped", slug="mapped", type="general", aliases=[]),
        status=201,
    )
    base = profiles[0]
    with c.store.read() as tx:
        model = c.taggers.manifest(tx, base["fingerprint"])
    post(
        api,
        "/api/tags/vocabularies",
        dict(
            version="review-mapped",
            namespace="synthetic",
            label_manifest_hash=model["labels"]["sha256"],
            mappings={"1": concept["concept_id"]},
        ),
        status=201,
    )
    profile = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=base["fingerprint"],
            vocabulary_pack_version="review-mapped",
            policy=base["policy"],
        ),
        status=201,
    )
    target = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            conflict_groups=[],
            members=[dict(source_id=profile["model_source_id"], profile_id=profile["profile_id"])],
        ),
        status=201,
    )
    activate(dual, target["source_set_id"], partial=True)
    post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=ids[0],
            target_key={"concept_id": concept["concept_id"]},
            action="SUPPRESS_PREDICTION",
            expected_target_revision=0,
        ),
    )
    drain(c)
    result = search(api, "NOT raw_tag:test_shape")
    assert result["count"] == 1 and result["unknown_count"] == 3


def test_suggestion_cursor_cannot_cross_equal_count_source_scope(dual):
    _, api, profiles, *_ = dual
    predict(dual)
    activate(dual)
    body = dict(
        field="raw_tag",
        scope="all_known",
        limit=1,
        query_schema_version=3,
        label_scope="PREDICTED",
        prediction_scope=scope(),
    )
    first = api.post("/api/query/suggestions", json=body).json()
    assert first["next_cursor"] and first["items"][0]["match_count"] == 4
    valid = api.post("/api/query/suggestions", json={**body, "cursor": first["next_cursor"]})
    assert valid.status_code == 200 and valid.json()["items"][0]["match_count"] == 0
    invalid = api.post(
        "/api/query/suggestions",
        json={
            **body,
            "cursor": first["next_cursor"],
            "prediction_scope": scope([profiles[0]["model_source_id"]]),
        },
    )
    assert invalid.status_code == 409 and invalid.json()["error"]["code"] == "CURSOR_STALE"


def test_album_preview_registry_change_cannot_save_but_old_receipt_survives(dual):
    c, api, *_ = dual
    c.collections.enabled = True
    predict(dual)
    activate(dual)
    definition = album_definition(api, scope())
    token = api.post("/api/albums/preview", json={"definition": definition}).json()["preview_token"]
    body = dict(definition=definition, preview_token=token)
    saved = post(api, "/api/albums", body, "saved-before-change", 201)
    with c.store.write() as tx:
        c.store.bump(tx, "source_registry")
    failed = post(api, "/api/albums", body, status=409)
    assert failed["error"]["code"] == "ALBUM_PREVIEW_STALE"
    assert post(api, "/api/albums", body, "saved-before-change", 201) == saved


def test_album_fixed_removed_source_does_not_fall_back_to_remaining(dual):
    c, api, profiles, *_ = dual
    c.collections.enabled = True
    predict(dual)
    activate(dual)
    definition = album_definition(api, scope([profiles[0]["model_source_id"]]))
    token = api.post("/api/albums/preview", json={"definition": definition}).json()["preview_token"]
    album = post(api, "/api/albums", dict(definition=definition, preview_token=token), status=201)
    p = profiles[1]
    target = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            conflict_groups=[],
            members=[dict(source_id=p["model_source_id"], profile_id=p["profile_id"])],
        ),
        status=201,
    )
    activate(dual, target["source_set_id"])
    path = f"/api/albums/{album['album_id']}"
    assert api.get(path).json()["reason_code"] == "SOURCE_SCOPE_UNAVAILABLE"
    assert api.get(path + "/items").json()["error"]["code"] == "SOURCE_SCOPE_UNAVAILABLE"
    assert search(api)["count"] == 4
    post(api, path + "/archive", dict(expected_revision=1))
