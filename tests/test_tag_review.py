# ruff: noqa: F811
import pytest
from test_annotations_api import post
from test_auto_tags import queue, tagged  # noqa: F401

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.platform.config import Settings
from services.worker.main import run_worker


def view(case, pid=None):
    _, api, p, aid, *_ = case
    return api.get(f"/api/assets/{aid}/tag-review", params={"profile_id": pid or p["profile_id"]})


def test_candidates_threshold_suppression_undo_no_activation(tagged):
    c, api, p, aid, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    c.tagging.enabled = False
    r = view(tagged)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["active_profile_id"] is None
    labels = data["models"][0]["candidates"]
    assert [r["raw_tag"] for r in labels] == ["test_shape"]
    label = labels[0]
    saved = post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=aid,
            target_key=label["target_key"],
            action="SUPPRESS_PREDICTION",
            expected_target_revision=0,
        ),
    )
    result = view(tagged).json()["models"][0]["candidates"][0]
    assert result["suppression_event_id"] == saved["event_id"] and result["score"] == 0.9
    post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=aid,
            target_key=label["target_key"],
            action="RETRACT",
            target_event_id=saved["event_id"],
            expected_target_revision=1,
        ),
    )
    assert view(tagged).json()["models"][0]["candidates"][0]["suppression_event_id"] is None
    with c.store.read() as tx:
        assert c.tag_governance.active(tx)["profile_id"] is None
        assert c.retrieval_plans.repo.rows(tx, "consumptions") == []


@pytest.mark.parametrize(
    "threshold,enabled,groups,margin,n,conflicts",
    [
        (0.2, ["general"], [], 0, 2, 0),
        (0.91, ["general"], [], 0, 0, 0),
        (0.1, [], [], 0, 0, 0),
        (0.1, ["general"], [["0", "1"]], 0.8, 0, 2),
        (0.1, ["general"], [["0", "1"]], 0.5, 1, 0),
    ],
)
def test_candidates_reuse_exact_profile_rules(tagged, threshold, enabled, groups, margin, n, conflicts):
    c, api, p, aid, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    revised = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=p["fingerprint"],
            vocabulary_pack_version="synthetic-v1",
            policy=dict(
                thresholds={"general": threshold},
                enabled_categories=enabled,
                mutual_exclusions=groups,
                margin=margin,
            ),
        ),
        status=201,
    )
    case = (c, api, revised, aid, *tagged[4:])
    queue(case)
    run_worker(c, once=True)
    data = view(case).json()["models"][0]
    assert len(data["candidates"]) == n and len(data["conflicts"]) == conflicts


def test_missing_and_usage_are_idempotent_suggestions_and_restore(tagged, tmp_path):
    c, api, p, aid, *_ = tagged
    with c.store.read() as tx:
        before = c.store.revision(tx, "taxonomy")
        jobs = len(c.jobs.list(tx)["items"])
    for kind in ["MISSING_TAG", "USABILITY"]:
        body = dict(asset_id=aid, profile_ids=[p["profile_id"]], kind=kind, message="自然语言反馈")
        row = post(api, "/api/tags/review-feedback", body, key=kind, status=201)
        assert (
            post(api, "/api/tags/review-feedback", body, key=kind, status=201)["feedback_id"]
            == row["feedback_id"]
        )
    rows = api.get("/api/tags/review-feedback", params={"asset_id": aid}).json()["items"]
    assert len(rows) == 2
    fid = rows[0]["feedback_id"]
    post(api, f"/api/tags/review-feedback/{fid}/retract", {"expected_revision": 1})
    assert (
        post(api, f"/api/tags/review-feedback/{fid}/retract", {"expected_revision": 1}, status=409)["error"][
            "code"
        ]
        == "FEEDBACK_REVISION_CONFLICT"
    )
    with c.store.read() as tx:
        assert c.store.revision(tx, "taxonomy") == before and len(c.jobs.list(tx)["items"]) == jobs
        assert c.tag_governance.history(tx) == []
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(Settings(data_dir=tmp_path / "restored", modules={"taxonomy": True}))
    with restored.store.read() as tx:
        result = restored.tag_review.feedback.list(tx, aid)
        assert len(result) == 2 and {r["state"] for r in result} == {"OPEN", "RETRACTED"}
        assert restored.tag_governance.active(tx)["profile_id"] is None
    restored.store.engine.dispose()


def test_review_invalid_scope_and_disabled_module(tagged):
    c, api, p, aid, *_ = tagged
    assert (
        api.get(f"/api/assets/{aid}/tag-review", params=[("profile_id", p["profile_id"])] * 2).status_code
        == 422
    )
    assert view(tagged, "missing").status_code == 404
    post(
        api,
        "/api/tags/review-feedback",
        dict(asset_id=aid, profile_ids=[p["profile_id"]], kind="MISSING_TAG", message="   "),
        status=422,
    )
    c.tags.enabled = False
    assert view(tagged).status_code == 503


def test_corrupt_complete_output_is_not_zero_candidates(tagged):
    c, api, p, aid, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    with c.store.read() as tx:
        row = c.taggers.repo.rows(tx, "tag_prediction_artifacts")[0]
    (c.settings.data_dir / row["output_ref"]).write_text("{}")
    response = view(tagged)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "TAG_ARTIFACT_INVALID"


def test_feedback_cursor_stales_after_other_tab_retraction(tagged):
    _, api, p, aid, *_ = tagged
    for text in ["one", "two"]:
        post(
            api,
            "/api/tags/review-feedback",
            dict(asset_id=aid, profile_ids=[p["profile_id"]], kind="USABILITY", message=text),
            status=201,
        )
    page = api.get("/api/tags/review-feedback", params={"asset_id": aid, "limit": 1}).json()
    post(
        api, f"/api/tags/review-feedback/{page['items'][0]['feedback_id']}/retract", {"expected_revision": 1}
    )
    assert (
        api.get(
            "/api/tags/review-feedback", params={"asset_id": aid, "limit": 1, "cursor": page["next_cursor"]}
        ).status_code
        == 409
    )


def test_all_scores_are_filtered_not_only_first_raw_page(tmp_path):
    from fastapi.testclient import TestClient
    from PIL import Image

    from scripts.synthetic_tagger import register_synthetic_tagger
    from services.api.app import create_app

    c = build(
        Settings(data_dir=tmp_path / "data", modules={"taxonomy": True, "vision_tagger": True}),
        initialize=True,
    )
    source = tmp_path / "source"
    source.mkdir()
    Image.new("RGB", (12, 12), "blue").save(source / "one.png")
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(source), "synthetic")
        c.workflows.queue(tx, lib["library_id"])
    run_worker(c, once=True)
    model, _, _ = register_synthetic_tagger(c, tmp_path, label_count=40)
    with c.store.write() as tx:
        m = c.taggers.manifest(tx, model["fingerprint"])
        p = c.tags.create_profile(
            tx,
            dict(
                tagger_fingerprint=model["fingerprint"],
                vocabulary_pack_version="synthetic-v1",
                policy=dict(
                    thresholds={"general": 0.5},
                    enabled_categories=["general"],
                    mutual_exclusions=[],
                    margin=0,
                ),
            ),
            m,
        )
        aid = c.assets.list_assets(tx, [], False, "imported_asc", None, 10)["items"][0]["asset_id"]
        asset = c.assets.detail(tx, aid)
        row = c.taggers.prepare_output(asset, model["fingerprint"], m, [0.01] * 39 + [0.99])
        c.taggers.save(tx, row)
        c.tags.assignment(tx, p["profile_id"], aid, "READY", prediction_id=row["prediction_id"])
    with TestClient(create_app(c, "test")) as api:
        api.headers.update({"Authorization": "Bearer test"})
        data = api.get(f"/api/assets/{aid}/tag-review", params={"profile_id": p["profile_id"]}).json()
        assert [r["label_id"] for r in data["models"][0]["candidates"]] == ["39"]
    c.store.engine.dispose()


def test_schema12_backup_restores_and_migrates_without_losing_assets(tagged, tmp_path):
    from sqlalchemy import text

    from pvi_core.platform.adapters.database import Database

    c, _, _, aid, *_ = tagged
    from execution_recipe_fixtures import revert_fixture_prediction_table

    revert_fixture_prediction_table(c.store)
    with c.store.engine.begin() as connection:
        from source_correction_fixtures import remove_read_integrity

        remove_read_integrity(connection)
        for table in ("tag_source_prediction_groups", "tag_source_builds", "tag_source_chunks"):
            connection.execute(text("DROP TABLE " + table))
        connection.execute(text("ALTER TABLE tag_prediction_settings DROP COLUMN source_set_id"))
        connection.execute(text("ALTER TABLE tag_projections DROP COLUMN source_set_id"))
        connection.execute(text("ALTER TABLE tag_projections DROP COLUMN format_version"))
        connection.execute(text("DELETE FROM revisions WHERE name='source_registry'"))
        for table in (
            "tag_source_migrations",
            "tag_source_active",
            "tag_source_sets",
            "tag_profile_source_links",
            "tag_model_sources",
        ):
            connection.execute(text("DROP TABLE " + table))
        connection.execute(text("DROP TABLE tag_review_feedback"))
        connection.execute(text("UPDATE alembic_version SET version_num='0012_collections'"))
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "old-backup")
    maintenance().restore(tmp_path / "old-backup", tmp_path / "old-restored")
    restored = Database(tmp_path / "old-restored")
    restored.check_schema(allow_old=True)
    restored.initialize()
    assert restored.schema_version() == SCHEMA_HEAD
    with restored.read() as tx:
        assert tx.connection.execute(text("SELECT asset_id FROM assets")).scalar_one() == aid
        assert tx.connection.execute(text("SELECT count(*) FROM tag_review_feedback")).scalar_one() == 0
    restored.engine.dispose()


def test_feedback_context_preserves_left_to_right_order(tagged):
    _, api, p, aid, *_ = tagged
    second = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=p["fingerprint"],
            vocabulary_pack_version="synthetic-v1",
            policy=dict(
                thresholds={"general": 0.7}, enabled_categories=["general"], mutual_exclusions=[], margin=0
            ),
        ),
        status=201,
    )
    order = [second["profile_id"], p["profile_id"]]
    row = post(
        api,
        "/api/tags/review-feedback",
        dict(asset_id=aid, profile_ids=order, kind="MISSING_TAG", message="左侧缺少雨伞"),
        status=201,
    )
    assert row["profile_ids"] == order
