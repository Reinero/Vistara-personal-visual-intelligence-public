from concurrent.futures import ThreadPoolExecutor

import pytest
from test_annotation_workbench import group_ready
from test_annotations_api import P as A
from test_annotations_api import post
from test_retrieval_plans import P, create_locked, plans  # noqa: F401

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.evaluation.annotation import digest
from scripts.register_retrieval_source import record_bundle_history
from services.worker.main import run_worker

SECRET = "sealed C02 pristine composition"


@pytest.fixture
def sealed(plans):  # noqa: F811
    c, api, body, pool, _ = plans
    dev = {"text": "development scene", "language": "en", "category": "SCENE", "intent_id": "dev-c02"}
    c.annotations.templates["c02"] = {"version": "1", "name": "dev", "assets": pool, "queries": [dev]}
    pid = post(
        api,
        A,
        {"name": "group source", "source": {"template_id": "c02", "template_version": "1"}},
        status=202,
    )["project_id"]
    run_worker(c, once=True)
    group_ready(c, api, pid)
    queries = [{"text": SECRET, "language": "en", "category": "COMPOSITION", "intent_id": "sealed-c02"}]
    source = {"name": "受控合成来源", "queries": queries, "source_project_id": pid, "history_reviewed": True}
    c.sealed_access.sources["source"] = {**source, "version": digest(source)}
    return c, api, body, pid, queries, {"source_id": "source", "source_version": digest(source)}


def registered(sealed):
    c, api, body, pid, queries, registration = sealed
    batch = post(api, "/api/evaluation/retrieval-batches", registration, status=201)
    plan = create_locked(api, {**body, "batch_id": batch["batch_id"]})
    return batch, plan


def opened(api, plan, key=None):
    return post(
        api,
        P + f"/{plan['plan_id']}/annotation-project",
        {"expected_revision": plan["revision"], "confirm_reservation": True},
        key=key,
        status=201,
    )


def test_controlled_registration_and_plan_scoped_reads(sealed):
    c, api, _, _, _, registration = sealed
    sources = api.get("/api/evaluation/retrieval-sources")
    assert SECRET not in sources.text and sources.json()["items"][0]["available"]
    post(api, "/api/evaluation/retrieval-batches", {**registration, "path": "arbitrary"}, status=422)
    post(api, "/api/evaluation/retrieval-batches", {**registration, "source_version": "stale"}, status=409)
    batch, plan = registered(sealed)
    assert batch["controlled"]
    root = P + f"/{plan['plan_id']}/annotation-project"
    assert api.get(root).status_code == 404
    post(api, root, {"expected_revision": 1, "confirm_reservation": True}, status=409)
    first = opened(api, plan, "open-once")
    assert opened(api, plan, "open-once") == first
    assert opened(api, plan) == first
    view = api.get(root).json()
    assert view["queries"][0]["text"] == SECRET and not view["grading_available"]
    qid = view["queries"][0]["query_version"]
    item = api.get(root + f"/items?query_version={qid}").json()["items"][0]
    for suffix in (
        "",
        "/queries",
        "/items",
        f"/items/{item['item_id']}",
        f"/items/{item['item_id']}/history",
        "/position",
        "/issues",
        "/clusters",
        "/snapshots",
        "/ranking-runs",
        "/reports",
    ):
        response = api.get(A + f"/{first['project_id']}" + suffix)
        assert response.status_code == 404, (suffix, response.text)
        assert SECRET not in response.text
    assert first["project_id"] not in api.get(A).text
    assert SECRET not in api.get("/api/evaluation/annotation-templates").text
    assert SECRET not in api.get(P).text
    post(api, A + f"/{first['project_id']}/clone", {"name": "escape", "expected_revision": 1}, status=404)
    post(api, A + f"/{first['project_id']}/queries", {"text": "escape", "intent_id": "escape"}, status=404)
    post(api, P + f"/{plan['plan_id']}/run", {}, status=503)
    receipt = api.post(
        "/api/operations/resolve", json={"method": "POST", "path": root, "idempotency_key": "open-once"}
    )
    assert receipt.json()["state"] == "FOUND" and SECRET not in receipt.text


@pytest.mark.parametrize("field", ["text", "intent_id"])
def test_retired_development_queries_cannot_be_sealed(sealed, field):
    c, api, _, pid, queries, _ = sealed
    q = post(api, A + f"/{pid}/queries", queries[0], status=201)
    post(
        api,
        A + f"/{pid}/queries/{q['query_version']}/revise",
        {
            "expected_query_revision": 1,
            "text": "replacement",
            "intent_id": "replacement",
            "language": "en",
            "category": "OTHER",
        },
        status=201,
    )
    altered = {**queries[0], "text": "new wording", "intent_id": "new intent"}
    altered[field] = "  " + queries[0][field].upper() + "  "
    source = {
        "name": "historical collision",
        "queries": [altered],
        "source_project_id": pid,
        "history_reviewed": True,
    }
    c.sealed_access.sources["bad"] = {**source, "version": digest(source)}
    post(
        api,
        "/api/evaluation/retrieval-batches",
        {"source_id": "bad", "source_version": digest(source)},
        status=409,
    )


def test_test_intents_block_development_edit_template_and_historical_rankings(sealed):
    c, api, _, pid, queries, _ = sealed
    _, plan = registered(sealed)
    opened(api, plan)
    post(api, A + f"/{pid}/queries", queries[0], status=409)
    old = api.get(A + f"/{pid}/queries").json()["items"][0]
    post(
        api,
        A + f"/{pid}/queries/{old['query_version']}/revise",
        {**queries[0], "expected_query_revision": 1},
        status=409,
    )
    pool = c.annotations.templates["c02"]["assets"]
    c.annotations.templates["escape"] = {"name": "escape", "version": "1", "assets": pool, "queries": queries}
    assert "escape" not in api.get("/api/evaluation/annotation-templates").text
    post(api, A, {"name": "escape", "source": {"template_id": "escape", "template_version": "1"}}, status=409)
    del c.annotations.templates["escape"]
    # Even a legacy split=test label cannot cleanse already-generated rankings.
    record_bundle_history(c, {"queries": [{**queries[0], "split": "test"}], "rankings": {"model": {}}})
    response = api.get(P + f"/{plan['plan_id']}/annotation-project")
    assert response.status_code == 409 and SECRET not in response.text
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "batch_uses", plan_id=plan["plan_id"])


def test_two_plans_race_to_open_and_failure_rolls_back_everything(sealed, monkeypatch):
    c, api, body, _, _, _ = sealed
    batch, first = registered(sealed)
    second = create_locked(api, {**body, "batch_id": batch["batch_id"]})
    original = c.annotations.repo.insert

    def fail(tx, table, values):
        if table == "projects" and values["purpose"] == "TEST":
            raise RuntimeError("injected project failure")
        return original(tx, table, values)

    monkeypatch.setattr(c.annotations.repo, "insert", fail)
    with pytest.raises(RuntimeError):
        opened(api, first)
    with c.store.read() as tx:
        assert not c.retrieval_plans.repo.rows(tx, "batch_uses")
        assert not c.annotations.repo.rows(tx, "projects", purpose="TEST")
    monkeypatch.setattr(c.annotations.repo, "insert", original)

    def attempt(plan):
        return api.post(
            P + f"/{plan['plan_id']}/annotation-project",
            json={"expected_revision": 2, "confirm_reservation": True},
            headers={"Idempotency-Key": plan["plan_id"]},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt, [first, second]))
    assert sorted(r.status_code for r in results) == [201, 409]
    with c.store.read() as tx:
        assert len(c.retrieval_plans.repo.rows(tx, "project_links")) == 1
        assert len(c.annotations.repo.rows(tx, "projects", purpose="TEST")) == 1


def test_source_revision_and_compute_disable_close_reads_without_releasing_use(sealed):
    c, api, _, pid, _, _ = sealed
    _, plan = registered(sealed)
    opened(api, plan)
    root = P + f"/{plan['plan_id']}/annotation-project"
    c.retrieval_plans.compute = False
    assert api.get(root).status_code == 503
    c.retrieval_plans.compute = True
    group = api.get(A + f"/{pid}/clusters").json()["items"][0]
    member = group["members"][0]
    post(
        api,
        A + f"/{pid}/assets/{member['asset_id']}/review",
        {"expected_review_revision": member["review_revision"], "reviewed": False},
    )
    assert api.get(root).status_code == 409
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "batch_uses", plan_id=plan["plan_id"])


def test_sealed_links_and_history_survive_backup(sealed, tmp_path):
    c, api, _, _, _, _ = sealed
    _, plan = registered(sealed)
    opened(api, plan)
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "sealed-backup")
    maintenance().restore(tmp_path / "sealed-backup", tmp_path / "sealed-restored")
    restored = build(c.settings.model_copy(update={"data_dir": tmp_path / "sealed-restored"}))
    with restored.store.read() as tx:
        assert restored.sealed_access.view(tx, plan["plan_id"])["queries"][0]["text"] == SECRET
        assert tx.connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
    restored.store.engine.dispose()


@pytest.mark.parametrize("search_first", [False, True])
def test_normal_search_cannot_bypass_purpose_guard(sealed, search_first):
    c, api, body, _, _, registration = sealed
    c.search.activate(body["candidate_id"], 0)
    if search_first:
        assert api.post("/api/search/visual", json={"text": SECRET}).status_code == 200
        post(api, "/api/evaluation/retrieval-batches", registration, status=409)
    else:
        registered(sealed)
        response = api.post("/api/search/visual", json={"text": "  " + SECRET.upper() + "  "})
        assert response.status_code == 409 and "results" not in response.text


def test_template_history_persists_after_configuration_removal(sealed):
    import json

    from pvi_core.kernel.types import PVIError

    c, _, _, _, queries, _ = sealed
    path = c.settings.data_dir / "config" / "annotation-templates.json"
    path.write_text(
        json.dumps({"historic": {"version": "1", "name": "historic", "queries": queries, "assets": []}}),
        encoding="utf-8",
    )
    restarted = build(c.settings)
    restarted.store.engine.dispose()
    path.unlink()
    restarted = build(c.settings)
    with restarted.store.read() as tx, pytest.raises(PVIError) as exc:
        restarted.sealed_access.g.check_development_history(tx, queries)
    assert exc.value.code == "TEST_MATERIAL_EXPOSED"
    restarted.store.engine.dispose()


def test_c01_batch_purpose_is_backfilled_by_c02_migration(tmp_path):
    import json
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    from pvi_core.evaluation.query_purpose import material_keys
    from pvi_core.platform.adapters.database import Database

    store = Database(tmp_path / "legacy-c01")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    keys = material_keys([{"text": SECRET, "intent_id": "legacy-test"}])
    manifest = {"material_keys": sorted(keys)}
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0006_retrieval_plans")
        conn.execute(
            text("INSERT INTO retrieval_batches VALUES ('batch',:j,:c,1,1,'legacy')"),
            {"j": json.dumps(manifest), "c": digest(manifest)},
        )
    store.initialize()
    with store.read() as tx:
        rows = tx.connection.execute(text("SELECT material_key,purpose FROM retrieval_query_purposes")).all()
        assert set(rows) == {(k, "TEST") for k in keys}
        assert tx.connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
    store.engine.dispose()


def test_bound_project_cannot_serve_replaced_query_content(sealed):
    c, api, _, _, _, _ = sealed
    _, plan = registered(sealed)
    opened(api, plan)
    root = P + f"/{plan['plan_id']}/annotation-project"
    view = api.get(root).json()
    with c.store.write() as tx:
        c.annotations.repo.update(
            tx,
            "queries",
            {"query_version": view["queries"][0]["query_version"]},
            {"text": "injected content"},
        )
    response = api.get(root)
    assert response.status_code == 409 and "injected content" not in response.text


def test_candidate_artifacts_checked_before_first_exposure(sealed, monkeypatch):
    from pvi_core.kernel.types import PVIError

    c, api, body, _, _, _ = sealed
    with c.store.read() as tx:
        baseline = c.search.candidate(tx, body["baseline_id"])
    all_assets, _ = c.search.all_assets()
    with pytest.raises(PVIError) as exc:
        c.search.verify_fixed_pool(baseline, [a["asset_id"] for a in all_assets])
    assert exc.value.code == "INDEX_POOL_MISMATCH"
    _, plan = registered(sealed)

    def broken(*args):
        raise PVIError("ENCODER_MISMATCH", "injected changed artifact", 409)

    monkeypatch.setattr(c.search, "verify_fixed_pool", broken)
    post(
        api,
        P + f"/{plan['plan_id']}/annotation-project",
        {"expected_revision": 2, "confirm_reservation": True},
        status=409,
    )
    with c.store.read() as tx:
        assert not c.retrieval_plans.repo.rows(tx, "batch_uses")


def test_legacy_benchmark_numeric_intent_without_category_is_recorded(sealed):
    from pvi_core.kernel.types import PVIError

    c, _, _, _, _, _ = sealed
    legacy = {"text": "historically ranked scene", "language": "en", "intent_id": 7, "split": "test"}
    record_bundle_history(c, {"queries": [legacy], "rankings": {"encoder": {"q": []}}})
    with c.store.read() as tx, pytest.raises(PVIError) as exc:
        c.sealed_access.g.check_development_history(tx, [{**legacy, "intent_id": "7"}])
    assert exc.value.code == "TEST_MATERIAL_EXPOSED"
