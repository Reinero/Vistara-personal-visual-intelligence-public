# ruff: noqa: F811
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_tag_projection import projected  # noqa: F401
from test_visual_search import add, configured

from services.api.app import create_app
from services.worker.main import run_worker


def test_visual_only_hybrid_does_not_require_taxonomy(tmp_path):
    c = configured(tmp_path)
    _, job = add(c, tmp_path / "one", "red")
    c.search.activate(job["checkpoint"]["generation_id"], 0)
    with TestClient(create_app(c, "test-session")) as api:
        api.headers.update({"Authorization": "Bearer test-session"})
        result = api.post(
            "/api/search/hybrid", json={"text": "red", "query_schema_version": 2, "label_scope": "EFFECTIVE"}
        )
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["projection_version"] is None
        assert data["results"][0]["channel_ranks"] == {"visual": 1, "tags": None}
        assert data["results"][0]["fusion_score"] == pytest.approx(1 / 61)
        assert (
            api.post(
                "/api/search/hybrid", json={"text": "red", "filter_query": "raw_tag:required"}
            ).status_code
            == 503
        )
    c.store.engine.dispose()


def test_rrf_uses_ranks_not_similarity_or_prediction_confidence(projected, monkeypatch):
    case, concept = projected
    c, api, _, original, source, *_ = case
    for i in range(3):
        Image.new("RGB", (35 + i, 35), (50 + i, 20, 70)).save(source / f"rank{i}.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    run_worker(c, once=True)
    assets = api.get("/api/assets").json()["items"]
    new = [a for a in assets if a["asset_id"] != original]
    first, second, third = new
    post(
        api,
        "/api/tags/corrections/batch",
        {
            "items": [
                {
                    "asset_id": a["asset_id"],
                    "target_key": {"concept_id": concept["concept_id"]},
                    "action": "ADD_CONFIRMED",
                    "expected_target_revision": 0,
                }
                for a in (second, third)
            ]
        },
    )
    run_worker(c, once=True)

    def ranked(*args, **kwargs):
        with c.store.read() as tx:
            rev = c.store.revision(tx)
        return {
            "results": [
                {**a, "visual_rank": i, "semantic_score": score}
                for i, (a, score) in enumerate([(first, 0.99), (second, 0.02), (third, 0.01)], 1)
            ],
            "catalog_revision": rev,
            "generation_id": None,
            "encoder_fingerprint": "synthetic",
            "warnings": [],
        }

    monkeypatch.setattr(c.search, "query", ranked)
    r = api.post(
        "/api/search/hybrid",
        json={
            "text": "synthetic",
            "tag_query": "canonical:test_shape",
            "query_schema_version": 2,
            "label_scope": "EFFECTIVE",
            "top_k": 2,
        },
    )
    assert r.status_code == 200, r.text
    hits = r.json()["results"]
    assert [h["asset_id"] for h in hits] == [second["asset_id"], third["asset_id"]]
    assert hits[0]["fusion_score"] == pytest.approx(1 / 62 + 1 / 61)
    assert hits[1]["fusion_score"] == pytest.approx(1 / 63 + 1 / 61)
    assert hits[0]["matched_evidence"][0]["origin"] == "HUMAN"


@pytest.mark.parametrize("damage", ["missing", "shape"])
def test_projection_damage_returns_controlled_error(projected, monkeypatch, damage):
    import json

    from pvi_core.kernel.tag_types import canonical, checksum

    case, _ = projected
    c, api, *_ = case
    original = c.tag_governance.repo.rows

    def rows(tx, table, **filters):
        result = original(tx, table, **filters)
        if table == "tag_projections":
            if damage == "missing":
                return []
            result = [dict(r) for r in result]
            value = json.loads(result[0]["data_json"])
            value.pop("profile_id")
            result[0].update(data_json=canonical(value), checksum=checksum(value))
        return result

    monkeypatch.setattr(c.tag_governance.repo, "rows", rows)
    r = api.post("/api/search/hybrid", json={"tag_query": "canonical:test_shape", "query_schema_version": 2})
    assert r.status_code in {409, 503}, r.text
    assert r.json()["error"]["code"] == "TAG_ARTIFACT_INVALID"
