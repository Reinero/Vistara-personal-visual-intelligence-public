# ruff: noqa: F811
import pytest
from test_annotations_api import post
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import SECRET, registered, sealed  # noqa: F401

from pvi_core.kernel.types import PVIError
from scripts.register_retrieval_source import record_bundle_history, stage


@pytest.mark.parametrize(
    "evidence",
    [
        {"rankings": {}},
        {"qrels": {"q1": {"asset": 0}}},
        {"qrels": {"q1": {"asset": "SKIP"}}},
        {"query_reviewed": ["q1"]},
        {"qrels": {"unmapped-query": {"asset": 0}}},
    ],
)
def test_manual_or_unknown_ranking_history_is_not_fresh_test(sealed, evidence):
    c, _, _, source_pid, queries, _ = sealed
    with c.store.read() as tx:
        pool = c.annotations.pool(tx, source_pid)
    bundle = {
        "queries": [{**queries[0], "query_id": "q1", "split": "test"}],
        "assets": [{"asset_id": a["asset_id"]} for a in pool],
        **evidence,
    }
    record_bundle_history(c, bundle)
    with pytest.raises(PVIError) as exc:
        stage(c, bundle, source_pid, "历史材料")
    assert exc.value.code == "TEST_MATERIAL_EXPOSED"


def test_unjudged_test_is_not_marked_exposed_by_empty_qrels(sealed):
    c, _, _, source_pid, queries, _ = sealed
    with c.store.read() as tx:
        pool = c.annotations.pool(tx, source_pid)
    bundle = {
        "queries": [{**queries[0], "query_id": "q1", "split": "test"}],
        "assets": [{"asset_id": a["asset_id"]} for a in pool],
        "qrels": {"q1": {}},
    }
    record_bundle_history(c, bundle)
    assert stage(c, bundle, source_pid, "新材料")["queries"][0]["text"] == SECRET


@pytest.mark.parametrize("invalid", [{"name": "incomplete"}, {"version": "broken", "queries": None}, None])
def test_invalid_catalog_entry_does_not_block_good_sources(sealed, invalid):
    c, api, _, _, _, _ = sealed
    c.sealed_access.sources["broken"] = invalid
    response = api.get("/api/evaluation/retrieval-sources")
    assert response.status_code == 200
    rows = {r["source_id"]: r for r in response.json()["items"]}
    assert rows["source"]["available"]
    assert not rows["broken"]["available"]
    post(
        api,
        "/api/evaluation/retrieval-batches",
        {"source_id": "broken", "source_version": "broken"},
        status=409,
    )


def test_post_registration_manual_history_revokes_read_but_not_reservation(sealed):
    from test_retrieval_plans import P
    from test_sealed_access import opened

    c, api, _, _, queries, _ = sealed
    _, plan = registered(sealed)
    opened(api, plan)
    record_bundle_history(
        c, {"queries": [{**queries[0], "query_id": "q1", "split": "test"}], "qrels": {"q1": {"asset": 0}}}
    )
    assert api.get(P + f"/{plan['plan_id']}/annotation-project").status_code == 409
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "batch_uses", plan_id=plan["plan_id"])
