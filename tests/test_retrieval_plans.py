import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from test_annotations_api import post
from test_visual_search import add, configured

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.types import PVIError
from services.api.app import create_app

P = "/api/evaluation/retrieval-plans"
SECRET = "never expose this sealed query"


@pytest.fixture
def plans(tmp_path):
    c = configured(tmp_path)
    library, first = add(c, tmp_path / "red", "red")
    _, second = add(c, tmp_path / "blue", "blue")
    with c.store.write() as tx:
        asset = c.assets.list_assets(tx, [library["library_id"]], False, "imported_asc", None, 50)["items"][0]
        sha = c.assets.annotation_availability(tx, [asset["asset_id"]])[asset["asset_id"]]["sha256"]
        pool = [{"asset_id": asset["asset_id"], "sha256": sha}]
        queries = [{"text": SECRET, "intent_id": "sealed-intent", "language": "en", "category": "OTHER"}]
        batch = c.retrieval_plans.register_batch(tx, pool, queries)
    with TestClient(create_app(c, "test")) as api:
        api.headers["Authorization"] = "Bearer test"
        body = {
            "batch_id": batch["batch_id"],
            "candidate_id": second["checkpoint"]["generation_id"],
            "baseline_id": first["checkpoint"]["generation_id"],
        }
        yield c, api, body, pool, queries
    c.store.engine.dispose()


def create_locked(api, body):
    plan = post(api, P, body, status=201)
    return post(api, P + f"/{plan['plan_id']}/lock", {"expected_revision": 1})


def test_metadata_lock_idempotency_and_closed_content(plans):
    c, api, body, _, _ = plans
    draft = post(api, P, body, status=201, key="create-plan")
    assert post(api, P, body, status=201, key="create-plan") == draft
    pid = draft["plan_id"]
    with c.store.write() as tx, pytest.raises(PVIError) as exc:
        c.retrieval_plans.reserve(tx, pid)
    assert exc.value.code == "PLAN_NOT_LOCKED"
    locked = post(api, P + f"/{pid}/lock", {"expected_revision": 1}, key="lock-plan")
    assert locked["checksum"] == draft["checksum"] and locked["state"] == "LOCKED"
    assert post(api, P + f"/{pid}/lock", {"expected_revision": 1}, key="lock-plan") == locked
    post(api, P + f"/{pid}/lock", {"expected_revision": 1}, status=409)
    for path in (P, P + f"/{pid}", "/api/evaluation/retrieval-batches"):
        response = api.get(path)
        assert response.status_code == 200
        assert SECRET not in response.text and "sealed-intent" not in response.text
        assert "asset_id" not in response.text
    for action in ("annotation-project", "run"):
        response = api.post(P + f"/{pid}/{action}", json={})
        assert response.status_code == 503
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "batch_uses") == []
    assert api.get("/api/evaluation/annotation-templates").json()["items"] == []


def test_concurrent_reservation_one_winner_and_same_plan_recovery(plans):
    c, api, body, _, _ = plans
    ids = [create_locked(api, body)["plan_id"] for _ in range(2)]

    def reserve(pid):
        try:
            with c.store.write() as tx:
                return c.retrieval_plans.reserve(tx, pid)["plan_id"]
        except PVIError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        values = list(executor.map(reserve, ids))
    assert values.count("TEST_BATCH_ALREADY_ASSIGNED") == 1
    winner = next(v for v in values if v in ids)
    assert reserve(winner) == winner
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "batch_uses")) == 1
        assert len(c.retrieval_plans.repo.rows(tx, "material_uses")) == 2


@pytest.mark.parametrize("duplicate", ["text", "intent_id"])
def test_new_batch_identity_does_not_reuse_text_or_intent(plans, duplicate):
    c, api, body, pool, queries = plans
    original = create_locked(api, body)
    with c.store.write() as tx:
        c.retrieval_plans.reserve(tx, original["plan_id"])
        new_query = {**queries[0], "text": "another query", "intent_id": "another-intent"}
        new_query[duplicate] = "  " + queries[0][duplicate].upper() + "  "
        other = c.retrieval_plans.register_batch(tx, pool, [new_query])
    plan = create_locked(api, {**body, "batch_id": other["batch_id"]})
    with pytest.raises(PVIError) as exc, c.store.write() as tx:
        c.retrieval_plans.reserve(tx, plan["plan_id"])
    assert exc.value.code == "TEST_MATERIAL_ALREADY_ASSIGNED"
    with c.store.read() as tx:
        assert not c.retrieval_plans.repo.rows(tx, "batch_uses", plan_id=plan["plan_id"])
        assert len(c.retrieval_plans.repo.rows(tx, "material_uses")) == 2


def test_failed_atomic_open_does_not_leave_partial_reservation(plans):
    c, api, body, _, _ = plans
    plan = create_locked(api, body)
    with pytest.raises(RuntimeError), c.store.write() as tx:
        c.retrieval_plans.reserve(tx, plan["plan_id"])
        raise RuntimeError("simulate TEST project insert failure")
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "batch_uses") == []
        assert c.retrieval_plans.repo.rows(tx, "material_uses") == []


def test_manifest_corruption_and_candidate_changes_block_lock(plans):
    c, api, body, _, _ = plans
    plan = post(api, P, body, status=201)
    original = c.search.candidate

    def changed(tx, cid):
        return {**original(tx, cid), "manifest_checksum": "changed"}

    c.search.candidate = changed
    post(api, P + f"/{plan['plan_id']}/lock", {"expected_revision": 1}, status=409)
    c.search.candidate = original
    assert api.get(P + f"/{plan['plan_id']}").json()["state"] == "DRAFT"
    with c.store.write() as tx:
        c.retrieval_plans.repo.update(
            tx, "plans", {"plan_id": plan["plan_id"]}, {"manifest_json": json.dumps({})}
        )
    assert api.get(P + f"/{plan['plan_id']}").status_code == 409
    assert api.get("/api/evaluation/annotation-projects").status_code == 200


def test_reservations_survive_backup_and_disabled_compute(plans, tmp_path):
    c, api, body, _, _ = plans
    plan = create_locked(api, body)
    with c.store.write() as tx:
        c.retrieval_plans.reserve(tx, plan["plan_id"])
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(c.settings.model_copy(update={"data_dir": tmp_path / "restored"}))
    with restored.store.read() as tx:
        assert restored.retrieval_plans.view(tx, plan["plan_id"])["reserved"]
    restored.store.engine.dispose()
    c.retrieval_plans.compute = False
    assert api.get(P).status_code == 503
    assert api.get("/api/evaluation/annotation-projects").status_code == 200
