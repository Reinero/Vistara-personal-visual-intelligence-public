# ruff: noqa: F811
import pytest
from PIL import Image
from test_annotations_api import post
from test_auto_tags import queue, selection, tagged  # noqa: F401

from services.worker.main import run_worker


@pytest.fixture
def projected(tagged):
    c, api, _, aid, *_ = tagged
    concept = post(
        api,
        "/api/tags/concepts",
        {"canonical_name": "测试形状", "slug": "test_shape", "type": "general", "aliases": ["形状"]},
        status=201,
    )
    queue(tagged)
    run_worker(c, once=True)
    model = api.get("/api/tags/predictors").json()["items"][0]
    post(
        api,
        "/api/tags/vocabularies",
        {
            "version": "mapped-v1",
            "namespace": "synthetic",
            "label_manifest_hash": model["label_manifest_hash"],
            "mappings": {"1": concept["concept_id"]},
        },
        status=201,
    )
    profile = post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": model["fingerprint"],
            "vocabulary_pack_version": "mapped-v1",
            "policy": {
                "thresholds": {"general": 0.5},
                "enabled_categories": ["general"],
                "mutual_exclusions": [],
                "margin": 0,
            },
        },
        status=201,
    )
    case = (c, api, profile, aid, *tagged[4:])
    preview = selection(case)
    activation = post(
        api,
        f"/api/tags/prediction-profiles/{profile['profile_id']}/activate",
        {
            "selection_id": preview["selection_id"],
            "expected_activation_revision": 0,
            "confirm_partial": False,
        },
        status=202,
    )
    run_worker(c, once=True)
    assert api.get("/api/jobs/" + activation["job_id"]).json()["state"] == "SUCCEEDED"
    return case, concept


def query(api, text, scope="EFFECTIVE", version=2):
    r = api.post(
        "/api/search/tags", json={"tag_query": text, "query_schema_version": version, "label_scope": scope}
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_prediction_directly_searchable_but_not_confirmed(projected):
    case, concept = projected
    c, api, p, aid, *_ = case
    assert query(api, "tag:形状")["count"] == 1
    assert query(api, "canonical:test_shape", "CONFIRMED")["count"] == 0
    legacy = api.post("/api/search/tags", json={"tag_query": "NOT canonical:test_shape"}).json()
    assert legacy["label_scope"] == "CONFIRMED" and legacy["count"] == 1
    assert query(api, "NOT canonical:test_shape")["count"] == 0
    assert query(api, "raw_tag:blue_sky")["count"] == 0
    assert (
        api.post(
            "/api/search/tags", json={"tag_query": "raw_tag:test_shape", "label_scope": "EFFECTIVE"}
        ).status_code
        == 422
    )
    with c.store.read() as tx:
        rows = c.tags.repo.rows(tx, "tag_raw_observations", origin_kind="MODEL")
        assert len(rows) == 1 and rows[0]["review_status"] == "UNREVIEWED"
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []


def test_unknown_not_and_boolean_roundtrip(projected):
    case, _ = projected
    c, api, p, aid, source, _ = case
    Image.new("RGB", (28, 30), "red").save(source / "unknown.png")
    with c.store.write() as tx:
        lib = c.assets.libraries(tx)[0]
        c.workflows.queue(tx, lib["library_id"], True)
    run_worker(c, once=True)
    result = query(api, "NOT canonical:test_shape")
    assert result["count"] == 0 and result["unknown_count"] == 1
    text = '(canonical:test_shape OR raw_tag:"a b") AND NOT raw_tag:blue_sky'
    normal = api.post(
        "/api/query/normalize", json={"text": text, "query_schema_version": 2, "label_scope": "EFFECTIVE"}
    ).json()
    roundtrip = api.post(
        "/api/query/normalize",
        json={"expression": normal["expression"], "query_schema_version": 2, "label_scope": "EFFECTIVE"},
    ).json()
    assert normal["canonical_text"] == roundtrip["canonical_text"]
    assert query(api, normal["canonical_text"])["count"] == 1


def test_correction_suppression_retract_and_two_tabs(projected):
    case, concept = projected
    c, api, p, aid, *_ = case
    body = {
        "asset_id": aid,
        "target_key": {"concept_id": concept["concept_id"]},
        "action": "SUPPRESS_PREDICTION",
        "expected_target_revision": 0,
    }
    saved = post(api, "/api/tags/corrections", body, "suppress")
    assert post(api, "/api/tags/corrections", body, "suppress")["event_id"] == saved["event_id"]
    post(api, "/api/tags/corrections", body, status=409)
    assert (
        api.post(
            "/api/search/tags",
            json={"tag_query": "canonical:test_shape", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
        ).status_code
        == 503
    )
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape")["count"] == 0
    added = post(
        api, "/api/tags/corrections", {**body, "action": "ADD_CONFIRMED", "expected_target_revision": 1}
    )
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape", "CONFIRMED")["count"] == 1
    post(
        api,
        "/api/tags/corrections",
        {**body, "action": "RETRACT", "expected_target_revision": 2, "target_event_id": saved["event_id"]},
    )
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape")["count"] == 1
    # Retracting suppression cannot remove the independent human addition.
    assert query(api, "canonical:test_shape", "CONFIRMED")["count"] == 1
    post(
        api,
        "/api/tags/corrections",
        {**body, "action": "RETRACT", "expected_target_revision": 3, "target_event_id": added["event_id"]},
    )
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape", "CONFIRMED")["count"] == 0


def test_partial_activation_and_cas_conflict(tagged):
    c, api, p, aid, *_ = tagged
    preview = selection(tagged)
    path = f"/api/tags/prediction-profiles/{p['profile_id']}/activate"
    body = {"selection_id": preview["selection_id"], "expected_activation_revision": 0}
    post(api, path, body, status=409)
    queued = post(api, path, {**body, "confirm_partial": True}, status=202)
    # A second distinct frozen request at the same CAS revision cannot overwrite the winner.
    other = post(api, path, {**body, "confirm_partial": True}, status=202)
    assert other["job_id"] == queued["job_id"]
    run_worker(c, once=True)
    post(api, path, {**body, "confirm_partial": True}, status=409)
    assert query(api, "NOT raw_tag:test_shape")["unknown_count"] == 1


def test_batch_keeps_success_and_conflict_in_one_receipt(projected):
    case, concept = projected
    c, api, _, aid, *_ = case
    item = {
        "asset_id": aid,
        "target_key": {"concept_id": concept["concept_id"]},
        "action": "ADD_CONFIRMED",
        "expected_target_revision": 0,
    }
    result = post(
        api,
        "/api/tags/corrections/batch",
        {"items": [item, {**item, "expected_target_revision": 0}]},
        "batch",
    )
    assert [r["ok"] for r in result["results"]] == [True, False]
    assert post(api, "/api/tags/corrections/batch", {"items": [item, item]}, "batch") == result
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape", "CONFIRMED")["count"] == 1


def test_golden_syntax_limits_and_no_implicit_and(projected):
    _, concept = projected
    api = projected[0][1]
    for text in ["raw_tag:a raw_tag:b", "NOT", 'raw_tag:"broken', "bogus:x"]:
        assert api.post("/api/query/normalize", json={"text": text}).status_code == 400
    ok = " AND ".join(["raw_tag:a"] * 128)
    assert api.post("/api/query/normalize", json={"text": ok}).status_code == 200
    assert api.post("/api/query/normalize", json={"text": ok + " AND raw_tag:a"}).status_code == 400
    assert api.post("/api/query/normalize", json={"text": "NOT " * 17 + "raw_tag:a"}).status_code == 400


def test_suggestions_preview_and_library_share_membership(projected):
    case, _ = projected
    c, api, p, aid, *_ = case
    suggestion = api.post(
        "/api/query/suggestions",
        json={"field": "canonical", "q": "形状", "query_schema_version": 2, "label_scope": "EFFECTIVE"},
    ).json()["items"][0]
    assert (
        suggestion["match_count"] == 1
        and suggestion["predicted_only_count"] == 1
        and suggestion["confirmed_count"] == 0
    )
    expr = {"ast_version": 1, "tag_source": None, "root": suggestion["insertion_predicate"]}
    preview = api.post(
        "/api/query/preview", json={"expression": expr, "query_schema_version": 2, "label_scope": "EFFECTIVE"}
    ).json()
    library = api.get(
        "/api/assets",
        params={
            "filter_query": preview["canonical_text"],
            "query_schema_version": 2,
            "label_scope": "EFFECTIVE",
        },
    ).json()
    assert library["count"] == preview["count"] == 1 and library["items"][0]["asset_id"] == aid


@pytest.mark.parametrize("upgrade", [False, True])
def test_publication_rollback_disk_full_and_retry(projected, monkeypatch, upgrade):
    import errno

    case, _ = projected
    c, api, p, aid, *_ = case
    before = api.get("/api/tags/projection-state").json()
    if upgrade:
        build = post(api, "/api/tags/projections/rebuild", {}, status=202)
    else:
        with c.store.write() as tx:
            build = c.tag_projection.rebuild(tx)
    owner = c.source_sets.pub if upgrade else c.tag_governance
    method = "commit" if upgrade else "publish"
    original = getattr(owner, method)

    def disk(*args):
        original(*args)
        raise OSError(errno.ENOSPC, "injected")

    monkeypatch.setattr(owner, method, disk)
    run_worker(c, once=True)
    assert api.get("/api/jobs/" + build["job_id"]).json()["state"] == "FAILED"
    assert api.get("/api/tags/projection-state").json()["projection_id"] == before["projection_id"]
    assert query(api, "canonical:test_shape")["count"] == 1
    monkeypatch.setattr(owner, method, original)
    post(api, "/api/jobs/" + build["job_id"] + "/retry", {}, status=202)
    run_worker(c, once=True)
    assert api.get("/api/tags/projection-state").json()["projection_id"] != before["projection_id"]


def test_superseded_build_cannot_restore_rejected_tag(projected):
    case, concept = projected
    c, api, p, aid, *_ = case
    old = post(api, "/api/tags/projections/rebuild", {}, status=202)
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
    run_worker(c, once=True)
    assert api.get("/api/jobs/" + old["job_id"]).json()["state"] == "CANCELLED"
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape")["count"] == 0


def test_rollback_profile_preserves_new_correction(projected):
    case, concept = projected
    c, api, p, aid, *_ = case
    new = post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": p["fingerprint"],
            "vocabulary_pack_version": "mapped-v1",
            "policy": {
                "thresholds": {"general": 0.95},
                "enabled_categories": ["general"],
                "mutual_exclusions": [],
                "margin": 0,
            },
        },
        status=201,
    )
    preview = selection((c, api, new, aid, *case[4:]))
    post(
        api,
        f"/api/tags/prediction-profiles/{new['profile_id']}/activate",
        {"selection_id": preview["selection_id"], "expected_activation_revision": 1},
        status=202,
    )
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape")["count"] == 0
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
    run_worker(c, once=True)
    preview = selection(case)
    post(
        api,
        f"/api/tags/prediction-profiles/{p['profile_id']}/activate",
        {"selection_id": preview["selection_id"], "expected_activation_revision": 2},
        status=202,
    )
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape")["count"] == 0


def test_auto_new_assets_only_and_incremental_publish(projected):
    case, _ = projected
    c, api, p, aid, source, _ = case
    body = {
        "expected_revision": 1,
        "expected_active_profile_id": p["profile_id"],
        "library_scope": {"mode": "ALL_ENABLED", "ids": []},
        "auto_process_new": True,
    }
    # Activation pauses scheduling and increments settings revision.
    state = api.get("/api/tags/prediction-settings").json()
    body["expected_revision"] = state["revision"]
    post(api, "/api/tags/prediction-settings", body)
    Image.new("RGB", (23, 27), "orange").save(source / "new.png")
    with c.store.write() as tx:
        lib = c.assets.libraries(tx)[0]
        c.workflows.queue(tx, lib["library_id"], True)
    run_worker(c, once=True)
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape")["count"] == 2
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []


def test_tagger_disabled_still_publishes_saved_scores(projected):
    case, _ = projected
    c, api, p, aid, *_ = case
    c.tagging.enabled = False
    s = api.post(
        "/api/tags/predictions/preview-selection",
        json={"purpose": "ACTIVATE", "profile_id": p["profile_id"], "asset_ids": [aid]},
    ).json()
    post(
        api,
        f"/api/tags/prediction-profiles/{p['profile_id']}/activate",
        {"selection_id": s["selection_id"], "expected_activation_revision": 1},
        status=202,
    )
    run_worker(c, once=True)
    assert query(api, "raw_tag:test_shape")["count"] == 1
    c.tags.enabled = False
    assert api.post("/api/search/tags", json={"tag_query": "raw_tag:test_shape"}).status_code == 503
    assert api.get("/api/assets").status_code == 200


def test_query_cursor_and_expected_versions_reject_drift(projected):
    case, concept = projected
    c, api, p, aid, *_ = case
    before = query(api, "canonical:test_shape")
    post(
        api,
        "/api/tags/corrections",
        {
            "asset_id": aid,
            "target_key": {"concept_id": concept["concept_id"]},
            "action": "ADD_CONFIRMED",
            "expected_target_revision": 0,
        },
    )
    run_worker(c, once=True)
    r = api.post(
        "/api/search/tags",
        json={
            "tag_query": "canonical:test_shape",
            "query_schema_version": 2,
            "label_scope": "EFFECTIVE",
            "expected_taxonomy_revision": before["taxonomy_revision"],
        },
    )
    assert r.status_code == 409


@pytest.mark.parametrize("upgrade", [False, True])
def test_projection_process_exit_rolls_back_pointer(projected, upgrade):
    import subprocess
    import sys
    import time

    from sqlalchemy import text

    case, _ = projected
    c, api, p, aid, *_ = case
    before = api.get("/api/tags/projection-state").json()["projection_id"]
    if upgrade:
        build = post(api, "/api/tags/projections/rebuild", {}, status=202)
    else:
        with c.store.write() as tx:
            build = c.tag_projection.rebuild(tx)
    code = """
import os,sys
from pathlib import Path
from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.worker.main import run_worker
c=build(Settings(data_dir=Path(sys.argv[1]),modules={'taxonomy':True}))
owner=c.source_sets.pub if sys.argv[2]=='True' else c.tag_governance
method='commit' if sys.argv[2]=='True' else 'publish'
original=getattr(owner,method)
def crash(*args):
 original(*args)
 os._exit(29)
setattr(owner,method,crash)
run_worker(c,once=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(c.settings.data_dir), str(upgrade)],
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 29
    assert api.get("/api/tags/projection-state").json()["projection_id"] == before
    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE jobs SET lease_until=:t WHERE job_id=:j"),
            {"t": time.time() - 1, "j": build["job_id"]},
        )
    run_worker(c, once=True)
    assert api.get("/api/tags/projection-state").json()["projection_id"] != before


def test_mutual_conflict_stays_unknown_and_human_add_overrides(projected):
    case, concept = projected
    c, api, p, aid, *_ = case
    profile = post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": p["fingerprint"],
            "vocabulary_pack_version": "mapped-v1",
            "policy": {
                "thresholds": {"general": 0.1},
                "enabled_categories": ["general"],
                "mutual_exclusions": [["0", "1"]],
                "margin": 0.9,
            },
        },
        status=201,
    )
    preview = selection((c, api, profile, aid, *case[4:]))
    post(
        api,
        f"/api/tags/prediction-profiles/{profile['profile_id']}/activate",
        {"selection_id": preview["selection_id"], "expected_activation_revision": 1},
        status=202,
    )
    run_worker(c, once=True)
    assert query(api, "NOT canonical:test_shape")["unknown_count"] == 1
    post(
        api,
        "/api/tags/corrections",
        {
            "asset_id": aid,
            "target_key": {"concept_id": concept["concept_id"]},
            "action": "ADD_CONFIRMED",
            "expected_target_revision": 0,
        },
    )
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape")["count"] == 1


def test_alias_ambiguity_and_ast_node_path(projected):
    case, _ = projected
    c, api, *_ = case
    post(
        api,
        "/api/tags/concepts",
        {"canonical_name": "另一个形状", "slug": "another_shape", "aliases": ["形状"]},
        status=201,
    )
    result = api.post("/api/query/normalize", json={"text": "tag:形状"})
    assert result.status_code == 400 and result.json()["error"]["code"] == "AMBIGUOUS_ALIAS"
    bad = {
        "ast_version": 1,
        "tag_source": None,
        "root": {"kind": "not", "child": {"kind": "predicate", "field": "canonical", "value": "missing"}},
    }
    result = api.post("/api/query/normalize", json={"expression": bad})
    assert result.status_code == 400 and result.json()["error"]["details"]["node_path"] == "root/child"


def test_cancelled_activation_never_changes_pointer(projected):
    case, _ = projected
    c, api, p, *_ = case
    before = api.get("/api/tags/projection-state").json()
    selection_data = selection(case)
    job = post(
        api,
        f"/api/tags/prediction-profiles/{p['profile_id']}/activate",
        {"selection_id": selection_data["selection_id"], "expected_activation_revision": 1},
        status=202,
    )
    post(api, "/api/jobs/" + job["job_id"] + "/cancel", {})
    run_worker(c, once=True)
    assert api.get("/api/tags/projection-state").json() == before


def test_schema10_upgrade_preserves_registered_profiles(tagged, tmp_path):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from pvi_core.platform.adapters.database import Database

    store = Database(tmp_path / "old-ten")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0010_auto_tags")
        conn.exec_driver_sql("INSERT INTO tag_vocabularies VALUES('old','{}','hash','before')")
    store.check_schema(allow_old=True)
    store.initialize()
    with store.read() as tx:
        assert tx.connection.exec_driver_sql("SELECT version FROM tag_vocabularies").scalar() == "old"
        assert tx.connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
    store.engine.dispose()


def test_prediction_queries_do_not_reuse_sealed_query_text(projected):
    from pvi_core.evaluation.annotation import digest
    from pvi_core.evaluation.retrieval_plans import normalized
    from pvi_core.kernel.types import now

    case, _ = projected
    c, api, *_ = case
    text = "raw_tag:test_shape"
    with c.store.write() as tx:
        c.retrieval_plans.repo.insert(
            tx,
            "query_purposes",
            {
                "material_key": digest({"query_text": normalized(text)}),
                "purpose": "TEST",
                "origin": "synthetic-test",
                "created_at": now(),
            },
        )
    assert (
        api.post(
            "/api/search/tags",
            json={"tag_query": text, "query_schema_version": 2, "label_scope": "EFFECTIVE"},
        ).status_code
        == 409
    )
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []


def test_raw_suppression_is_not_broadened_after_mapping(projected):
    case, concept = projected
    c, api, _, aid, *_ = case
    post(
        api,
        "/api/tags/corrections",
        {
            "asset_id": aid,
            "target_key": {"namespace": "synthetic", "raw_category": "general", "raw_tag": "test_shape"},
            "action": "SUPPRESS_PREDICTION",
            "expected_target_revision": 0,
        },
    )
    run_worker(c, once=True)
    assert query(api, "canonical:test_shape")["count"] == 1
    detail = api.get(f"/api/assets/{aid}/tags").json()
    assert detail["warnings"] == [
        {
            "code": "RAW_TARGET_REMAPPED",
            "target_key": {"namespace": "synthetic", "raw_category": "general", "raw_tag": "test_shape"},
            "concept_id": concept["concept_id"],
        }
    ]
