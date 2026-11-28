# ruff: noqa: F811
import pytest
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_tag_projection import projected  # noqa: F401

from pvi_core.kernel.types import PVIError
from pvi_core.taxonomy.query_language import normalize


@pytest.mark.parametrize(
    "node",
    [
        {"kind": "predicate", "field": [], "value": "x"},
        {"kind": "predicate", "field": {}, "value": "x"},
        {"kind": "group", "op": [], "children": [{"kind": "predicate", "field": "raw_tag", "value": "x"}]},
        {"kind": "group", "op": {}, "children": []},
    ],
)
def test_untrusted_ast_returns_domain_error(node):
    with pytest.raises(PVIError) as caught:
        normalize({"ast_version": 1, "tag_source": None, "root": node}, [])
    assert caught.value.status == 400


def test_mapped_identity_cannot_bypass_disabled_prediction_category(projected):
    case, _ = projected
    _, api, p, *_ = case
    artist = post(
        api, "/api/tags/concepts", {"canonical_name": "作者", "slug": "author", "type": "artist"}, status=201
    )
    model = api.get("/api/tags/predictors").json()["items"][0]
    post(
        api,
        "/api/tags/vocabularies",
        {
            "version": "identity-bypass",
            "namespace": "synthetic",
            "label_manifest_hash": model["label_manifest_hash"],
            "mappings": {"1": artist["concept_id"]},
        },
        status=201,
    )
    post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": model["fingerprint"],
            "vocabulary_pack_version": "identity-bypass",
            "policy": p["policy"],
        },
        status=409,
    )


@pytest.mark.parametrize("endpoint", ["search", "preview", "gallery"])
def test_tag_results_reserve_development_purpose_before_return(projected, endpoint):
    from pvi_core.evaluation.annotation import digest
    from pvi_core.evaluation.retrieval_plans import normalized
    from pvi_core.kernel.types import now

    case, _ = projected
    c, api, *_ = case
    text = "  raw_tag:test_shape  "
    if endpoint == "search":
        response = api.post(
            "/api/search/tags",
            json={"tag_query": text, "query_schema_version": 2, "label_scope": "EFFECTIVE"},
        )
    elif endpoint == "preview":
        response = api.post(
            "/api/query/preview", json={"text": text, "query_schema_version": 2, "label_scope": "EFFECTIVE"}
        )
    else:
        response = api.get(
            "/api/assets",
            params={"filter_query": text, "query_schema_version": 2, "label_scope": "EFFECTIVE"},
        )
    assert response.status_code == 200, response.text
    with c.store.read() as tx:
        key = digest({"query_text": normalized(text)})
        assert (
            c.retrieval_plans.repo.rows(tx, "query_purposes", material_key=key)[0]["purpose"] == "DEVELOPMENT"
        )
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []
        with pytest.raises(PVIError):
            c.evaluation_workflows.plans.governance.check(
                tx, [{"text": text, "intent_id": "synthetic-new-intent"}], "TEST"
            )
    # Wrapped syntax must not hide a reserved raw request from the purpose guard.
    reserved = "(raw_tag:blue_sky)"
    with c.store.write() as tx:
        c.retrieval_plans.repo.insert(
            tx,
            "query_purposes",
            {
                "material_key": digest({"query_text": normalized(reserved)}),
                "purpose": "TEST",
                "origin": "synthetic",
                "created_at": now(),
            },
        )
    denied = api.post(
        "/api/search/tags",
        json={
            "tag_query": reserved,
            "filter_query": "raw_tag:test_shape",
            "query_schema_version": 2,
            "label_scope": "EFFECTIVE",
        },
    )
    assert denied.status_code == 409


def test_invalid_policy_categories_is_validation_failure(projected):
    case, _ = projected
    _, api, p, *_ = case
    post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": p["fingerprint"],
            "vocabulary_pack_version": p["vocabulary_version"],
            "policy": {**p["policy"], "enabled_categories": [[]]},
        },
        status=422,
    )


@pytest.mark.parametrize(
    "endpoint,body",
    [
        ("normalize", {"text": "raw_tag:x"}),
        ("preview", {"text": "raw_tag:x"}),
        ("suggestions", {"field": "raw_tag"}),
    ],
)
def test_unknown_query_version_uses_contract_error(projected, endpoint, body):
    _, api, *_ = projected[0]
    response = api.post("/api/query/" + endpoint, json={**body, "query_schema_version": 99})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "QUERY_SCHEMA_UNSUPPORTED"
