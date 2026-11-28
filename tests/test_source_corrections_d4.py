# ruff: noqa: F811
import pytest
from source_correction_fixtures import legacy_corrections
from sqlalchemy import event, text
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_multi_source_queries_d3 import scope, search
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401


def correction(p, aid, **extra):
    return dict(
        event_format_version=2,
        asset_id=aid,
        scope="SOURCE",
        model_source_id=p["model_source_id"],
        target_key=dict(namespace="synthetic", raw_category="general", raw_tag="test_shape"),
        action="SUPPRESS_PREDICTION",
        expected_target_revision=0,
        context_kind="DRAFT",
        expected_profile_id=p["profile_id"],
        **extra,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"action": "ADD_CONFIRMED"},
        {"scope": "GLOBAL", "model_source_id": None},
        {"expected_target_revision": True},
        {"event_format_version": 1},
    ],
)
def test_invalid_scoped_corrections_do_not_write(dual, changes):
    c, api, ps, ids, *_ = dual
    post(api, "/api/tags/corrections/v2", {**correction(ps[0], ids[0]), **changes}, status=422)
    with c.store.read() as tx:
        assert c.tag_governance.history(tx, ids[0], all_scopes=True) == []


def test_scoped_receipt_survives_module_disable_and_cursor_is_bound(dual):
    c, api, ps, ids, *_ = dual
    body = correction(ps[0], ids[0])
    saved = post(api, "/api/tags/corrections/v2", body, "saved-scope")
    c.tags.enabled = False
    assert post(api, "/api/tags/corrections/v2", body, "saved-scope") == saved
    assert (
        api.post(
            "/api/operations/resolve",
            json=dict(method="POST", path="/api/tags/corrections/v2", idempotency_key="saved-scope"),
        ).json()["state"]
        == "FOUND"
    )
    post(api, "/api/tags/corrections/v2", correction(ps[1], ids[0]), status=503)
    c.tags.enabled = True
    post(api, "/api/tags/corrections/v2", correction(ps[1], ids[0]))
    first = api.get("/api/tags/corrections/v2", params=dict(asset_id=ids[0], limit=1)).json()
    invalid = api.get(
        "/api/tags/corrections/v2", params=dict(asset_id=ids[1], cursor=first["next_cursor"], limit=1)
    )
    assert invalid.status_code == 409


def test_scoped_backup_roundtrip_preserves_independent_events(dual, tmp_path):
    from pvi_core.bootstrap.container import build, maintenance
    from pvi_core.platform.config import Settings

    c, api, ps, ids, *_ = dual
    predict(dual)
    activate(dual)
    post(api, "/api/tags/corrections/v2", correction(ps[0], ids[0]))
    drain(c)
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(Settings(data_dir=tmp_path / "restored", modules={"taxonomy": True}))
    try:
        with restored.store.read() as tx:
            history = restored.tag_governance.source_corrections.history(tx, ids[0])["items"]
            assert len(history) == 1 and history[0]["model_source_id"] == ps[0]["model_source_id"]
            result = restored.tag_projection.query(
                tx,
                "raw_tag:test_shape",
                dict(library_ids=[], include_hidden=False),
                3,
                "PREDICTED",
                prediction_scope=scope([ps[0]["model_source_id"]]),
            )
            assert result["count"] == 3
    finally:
        restored.store.engine.dispose()


def test_sources_have_independent_cas_and_retract_preserves_other_source(dual):
    c, api, ps, ids, *_ = dual
    predict(dual)
    activate(dual)
    a = post(api, "/api/tags/corrections/v2", correction(ps[0], ids[0]))
    b = post(api, "/api/tags/corrections/v2", correction(ps[1], ids[0]))
    assert a["revision"] == b["revision"] == 1
    post(api, "/api/tags/corrections/v2", correction(ps[0], ids[0]), status=409)
    drain(c)
    assert search(api)["count"] == 3
    post(
        api,
        "/api/tags/corrections/v2",
        {
            **correction(ps[0], ids[0]),
            "action": "RETRACT",
            "expected_target_revision": 1,
            "target_event_id": a["event_id"],
        },
    )
    drain(c)
    assert search(api)["count"] == 4
    assert search(api, prediction=scope(support="ALL"))["count"] == 3
    assert api.get("/api/tags/corrections", params={"asset_id": ids[0]}).json()["items"] == []


def test_draft_correction_feedback_identity_and_old_global_still_blocks(dual):
    c, api, ps, ids, *_ = dual
    predict(dual)
    body = correction(ps[0], ids[0])
    saved = post(api, "/api/tags/corrections/v2", body, "scope-once")
    assert post(api, "/api/tags/corrections/v2", body, "scope-once") == saved
    post(
        api,
        "/api/tags/corrections",
        {
            k: v
            for k, v in body.items()
            if k in {"asset_id", "target_key", "action", "expected_target_revision"}
        },
    )
    post(
        api,
        "/api/tags/corrections/v2",
        {**body, "action": "RETRACT", "target_event_id": saved["event_id"], "expected_target_revision": 1},
    )
    result = api.get(
        f"/api/assets/{ids[0]}/tag-review",
        params=[("profile_id", p["profile_id"]) for p in ps] + [("review_context_version", 2)],
    ).json()
    assert result["models"][0]["candidates"][0]["suppression_event_id"] is None
    assert result["models"][0]["candidates"][0]["suppression_scopes"] == ["LEGACY_NAMESPACE"]
    assert result["source_set_id"] is None
    fb = dict(
        review_context_version=2,
        asset_id=ids[0],
        profile_ids=[p["profile_id"] for p in ps],
        source_ids=[p["model_source_id"] for p in ps],
        source_set_id=None,
        kind="USABILITY",
        message="synthetic",
    )
    assert post(api, "/api/tags/review-feedback", fb, status=201)["source_ids"] == fb["source_ids"]
    post(api, "/api/tags/review-feedback", {**fb, "source_ids": list(reversed(fb["source_ids"]))}, status=409)


def test_published_context_rejects_changed_member_but_history_can_retract(dual):
    c, api, ps, ids, sid, *_ = dual
    predict(dual)
    activate(dual)
    body = {**correction(ps[0], ids[0]), "context_kind": "PUBLISHED", "expected_source_set_id": sid}
    saved = post(api, "/api/tags/corrections/v2", body)
    drain(c)
    preview = api.post("/api/tags/source-sets/deactivate-preview", json={}).json()
    post(
        api,
        "/api/tags/source-sets/deactivate",
        dict(
            selection_id=preview["selection_id"],
            expected_activation_revision=preview["activation_revision"],
            expected_projection_id=preview["expected_projection_id"],
            confirm=True,
        ),
        status=202,
    )
    drain(c)
    post(api, "/api/tags/corrections/v2", {**body, "expected_target_revision": 1}, status=409)
    post(
        api,
        "/api/tags/corrections/v2",
        {**body, "action": "RETRACT", "expected_target_revision": 1, "target_event_id": saved["event_id"]},
    )


def test_new_global_and_legacy_concept_share_revision(dual):
    _, api, _, ids, *_ = dual
    concept = post(
        api,
        "/api/tags/concepts",
        dict(canonical_name="fact", slug="fact", type="general", aliases=[]),
        status=201,
    )
    body = dict(
        asset_id=ids[0],
        target_key={"concept_id": concept["concept_id"]},
        action="ADD_CONFIRMED",
        expected_target_revision=0,
    )
    old = post(api, "/api/tags/corrections", body)
    post(api, "/api/tags/corrections/v2", dict(**body, event_format_version=2, scope="GLOBAL"), status=409)
    new = post(
        api,
        "/api/tags/corrections/v2",
        {
            **body,
            "event_format_version": 2,
            "scope": "GLOBAL",
            "action": "RETRACT",
            "expected_target_revision": 1,
            "target_event_id": old["event_id"],
        },
    )
    assert new["revision"] == 2
    assert len(api.get("/api/tags/corrections", params={"asset_id": ids[0]}).json()["items"]) == 2


def test_scope_migration_lossless_self_parent_and_failure_rolls_back(dual):
    c, api, _, ids, *_ = dual
    concept = post(
        api,
        "/api/tags/concepts",
        dict(canonical_name="fact", slug="fact", type="general", aliases=[]),
        status=201,
    )
    body = dict(
        asset_id=ids[0],
        target_key={"concept_id": concept["concept_id"]},
        action="ADD_CONFIRMED",
        expected_target_revision=0,
    )
    old = post(api, "/api/tags/corrections", body)
    post(
        api,
        "/api/tags/corrections",
        {**body, "action": "RETRACT", "expected_target_revision": 1, "target_event_id": old["event_id"]},
    )
    from execution_recipe_fixtures import revert_fixture_prediction_table

    revert_fixture_prediction_table(c.store)
    with c.store.write() as tx:
        legacy_corrections(tx.connection)
        tx.connection.execute(text("UPDATE alembic_version SET version_num='0015_source_publication'"))

    def fail(conn, cursor, statement, parameters, context, many):
        if statement.startswith("ALTER TABLE tag_review_feedback ADD COLUMN sources_json"):
            raise RuntimeError("synthetic migration fault")

    event.listen(c.store.engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic"):
            c.store.initialize()
    finally:
        event.remove(c.store.engine, "before_cursor_execute", fail)
    assert c.store.schema_version() == "0015_source_publication"
    c.store.initialize()
    with c.store.read() as tx:
        assert not tx.connection.execute(text("PRAGMA foreign_key_check")).fetchall()
    assert (
        api.get("/api/tags/corrections", params={"asset_id": ids[0]}).json()["items"][0]["event_id"]
        == old["event_id"]
    )


@pytest.mark.parametrize("version", ["0014_model_sources", "0015_source_publication"])
def test_old_backup_migrates_to_scoped_ledger_without_rewriting_event(dual, tmp_path, version):
    from pvi_core.bootstrap.container import build, maintenance
    from pvi_core.platform.adapters.database import Database
    from pvi_core.platform.config import Settings

    c, api, ps, ids, *_ = dual
    body = correction(ps[0], ids[0])
    old = post(
        api,
        "/api/tags/corrections",
        {
            k: v
            for k, v in body.items()
            if k in {"asset_id", "target_key", "action", "expected_target_revision"}
        },
    )
    from execution_recipe_fixtures import revert_fixture_prediction_table

    revert_fixture_prediction_table(c.store)
    with c.store.write() as tx:
        legacy_corrections(tx.connection)
        if version == "0014_model_sources":
            for name in ("tag_source_prediction_groups", "tag_source_builds", "tag_source_chunks"):
                tx.connection.execute(text("DROP TABLE " + name))
            tx.connection.execute(text("ALTER TABLE tag_projections DROP COLUMN source_set_id"))
            tx.connection.execute(text("ALTER TABLE tag_projections DROP COLUMN format_version"))
            tx.connection.execute(text("ALTER TABLE tag_prediction_settings DROP COLUMN source_set_id"))
            tx.connection.execute(text("DELETE FROM revisions WHERE name='source_registry'"))
        tx.connection.execute(text("UPDATE alembic_version SET version_num=:version"), {"version": version})
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "old-backup")
    maintenance().restore(tmp_path / "old-backup", tmp_path / "restored")
    migrated = Database(tmp_path / "restored")
    migrated.initialize()
    migrated.engine.dispose()
    restored = build(Settings(data_dir=tmp_path / "restored", modules={"taxonomy": True}))
    try:
        with restored.store.read() as tx:
            row = restored.tag_governance.history(tx, ids[0])[0]
            assert all(row[k] == old[k] for k in row)
            assert (
                restored.tag_governance.source_corrections.history(tx, ids[0])["items"][0]["scope"]
                == "LEGACY_NAMESPACE"
            )
            assert not tx.connection.execute(text("PRAGMA foreign_key_check")).fetchall()
    finally:
        restored.store.engine.dispose()
