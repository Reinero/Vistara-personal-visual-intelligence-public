# ruff: noqa: F811
"""D1 synthetic fixtures only; never touches the prepared four-image runtime."""

import json
from uuid import NAMESPACE_URL, uuid5

import pytest
from source_correction_fixtures import legacy_corrections
from sqlalchemy import event, text
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_tag_projection import projected, query  # noqa: F401

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.model_sources import singleton_definition, source_identity
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.platform.adapters.database import Database
from pvi_core.platform.config import Settings
from services.worker.main import run_worker

D1_TABLES = (
    "tag_source_migrations",
    "tag_source_active",
    "tag_source_sets",
    "tag_profile_source_links",
    "tag_model_sources",
)


def legacy_fixture(store):
    # Same legacy tables/rows as 0013; discard only synthetic D1 adjuncts.
    from execution_recipe_fixtures import revert_fixture_prediction_table

    revert_fixture_prediction_table(store)
    with store.write() as tx:
        legacy_corrections(tx.connection)
        for name in ("tag_source_prediction_groups", "tag_source_builds", "tag_source_chunks"):
            tx.connection.execute(text("DROP TABLE " + name))
        tx.connection.execute(text("ALTER TABLE tag_prediction_settings DROP COLUMN source_set_id"))
        tx.connection.execute(text("ALTER TABLE tag_projections DROP COLUMN source_set_id"))
        tx.connection.execute(text("ALTER TABLE tag_projections DROP COLUMN format_version"))
        tx.connection.execute(text("DELETE FROM revisions WHERE name='source_registry'"))
        for name in D1_TABLES:
            tx.connection.execute(text("DROP TABLE " + name))
        tx.connection.execute(text("UPDATE alembic_version SET version_num='0013_tag_review'"))


def snapshot(store, legacy_only=True):
    with store.read() as tx:
        names = (
            tx.connection.execute(text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"))
            .scalars()
            .all()
        )
        if legacy_only:
            names = [
                n
                for n in names
                if n
                not in (*D1_TABLES, "tag_source_prediction_groups", "tag_source_builds", "tag_source_chunks")
                and n
                not in {
                    "alembic_version",
                    "asset_organization_events",
                    "asset_selections",
                    "manual_member_results",
                    "manual_member_attempts",
                    "manual_member_batches",
                    "manual_album_members",
                    "manual_album_events",
                    "manual_albums",
                    "organization_batch_items",
                    "organization_attempts",
                    "asset_selection_usage",
                    "organization_batches",
                    "asset_selection_snapshots",
                    "tag_read_integrity",
                    "tag_assignment_integrity",
                    "ingest_preparations",
                    "ingest_batches",
                    "ingest_attempts",
                    "ingest_items",
                    "ingest_item_history",
                    "ingest_results",
                    "ingest_tag_intents",
                    "ingest_handoffs",
                    "ingest_handoff_groups",
                    "ingest_handoff_publications",
                }
            ]
        result = {
            n: [dict(r) for r in tx.connection.execute(text("SELECT * FROM " + n)).mappings()] for n in names
        }
        if legacy_only:
            assert result.pop("people_face_changes", []) == []
            assert result.pop("tag_source_input_pages", []) == []
            assert result.pop("tag_source_input_blobs", []) == []
            assert result.pop("tag_source_progress", []) == []
            assert result.pop("tag_source_progress_parts", []) == []
            assert result.pop("tag_user_aliases", []) == []
            assert result.pop("collection_lifecycle", []) == []
            for table in ("digikam_catalog_files", "digikam_collections", "digikam_import_assets",
                          "digikam_import_comments", "digikam_import_ratings", "digikam_import_sources",
                          "digikam_import_tags"):
                assert result.pop(table, []) == []
            # These tables and counters are derived by later migrations.
            result.pop("catalog_home_count", None)
            result.pop("sidebar_visible_assets", None)
            for row in result["job_items"]:
                assert row.pop("details_json", None) is None
            for table in ("people_faces", "people_scans", "people_edits", "people_imports"):
                assert result.pop(table, []) == []
            empty_people_index = [{"singleton": 1, "revision": 0, "distances": b"", "tree": "[]", "density": "[]"}]
            assert result.pop("people_index", empty_people_index) == empty_people_index
            assert result.pop("people_distance_base", empty_people_index) == empty_people_index
            assert result.pop("people_distance_rows", []) == []
            for table in ("assets", "libraries"):
                for row in result[table]:
                    assert row.pop("retired_at", None) is None
            assert result.pop("tag_execution_recipes", []) == []
            assert result.pop("tag_run_device_state", []) == []
            assert result.pop("tag_run_prediction_refs", []) == []
            for row in result["tag_prediction_artifacts"]:
                assert row.pop("execution_recipe_id", None) is None
            result["revisions"] = [
                r
                for r in result["revisions"]
                if r["name"] not in {"source_registry", "asset_user", "tag_aliases", "sidebar_visible"}
            ]
            for row in result["tag_correction_events"]:
                for column in (
                    "event_format_version",
                    "scope_key",
                    "scope",
                    "model_source_id",
                    "context_kind",
                    "expected_profile_id",
                    "expected_source_set_id",
                ):
                    row.pop(column, None)
            for row in result["tag_review_feedback"]:
                for column in ("review_context_version", "sources_json", "source_set_id"):
                    row.pop(column, None)
            for name in ("tag_projections", "tag_prediction_settings"):
                for row in result[name]:
                    row.pop("source_set_id", None)
                    if name == "tag_projections":
                        row.pop("format_version", None)
        return {n: sorted(rows, key=canonical) for n, rows in result.items()}


@pytest.mark.parametrize(
    "family,key", [("pixai-tagger-v1.0", "pixai"), ("SmilingWolf-wd-swinv2-tagger-v3", "wd-swinv2")]
)
def test_known_source_identity_is_fixed(family, key):
    assert source_identity(family) == (str(uuid5(NAMESPACE_URL, "pvi:model-source:v1:" + key)), key)
    assert source_identity(family.upper())[0] != source_identity(family)[0]


def test_source_registration_idempotence_and_profile_binding(tagged):
    c, api, p, _, _, path = tagged
    model = json.loads(path.read_text())
    sid, key = source_identity(model["tagger_id"])
    rows = api.get("/api/tags/model-sources").json()["items"]
    assert len(rows) == 1 and rows[0]["source_id"] == p["model_source_id"] == sid
    body = dict(
        source_key=key,
        model_family_key=model["tagger_id"],
        tagger_id=model["tagger_id"],
        display_name=model["tagger_id"],
    )
    first = post(api, "/api/tags/model-sources", body, "source-repeat", 201)
    assert post(api, "/api/tags/model-sources", body, "source-repeat", 201) == first
    post(api, "/api/tags/model-sources", dict(body, display_name="rename"), status=409)
    post(api, "/api/tags/model-sources", dict(body, source_key="ambiguous"), status=422)
    post(api, "/api/tags/model-sources", dict(body, tagger_id="unregistered"), status=422)
    profile_body = dict(
        tagger_fingerprint=p["fingerprint"], vocabulary_pack_version="synthetic-v1", policy=p["policy"]
    )
    before = len(api.get("/api/tags/prediction-profiles").json()["items"])
    post(api, "/api/tags/prediction-profiles", dict(profile_body, model_source_id="wrong-source"), status=422)
    assert len(api.get("/api/tags/prediction-profiles").json()["items"]) == before
    created = post(api, "/api/tags/prediction-profiles", dict(profile_body, model_source_id=sid), status=201)
    assert created["model_source_id"] == sid
    assert api.get("/api/tags/source-set-state").json()["active_source_set_id"] is None
    caps = api.get("/api/capabilities").json()
    assert caps["features"]["taxonomy.model_sources"]["available"]
    assert caps["features"]["taxonomy.multi_source"]["available"]
    assert caps["features"]["query.v3"]["available"]
    assert caps["features"]["taxonomy.source_corrections"]["available"]
    assert caps["max_active_model_sources"] == 2
    assert api.post("/api/tags/source-sets", json={}).status_code == 422
    c.tags.enabled = False
    assert api.get("/api/tags/model-sources").status_code == 503


def test_custom_source_name_survives_implicit_profile_creation(tagged):
    c, api, p, _, _, path = tagged
    data = json.loads(path.read_text())
    data["tagger_id"] = "new-synthetic-family"
    data["revision"] = "two"
    path.write_text(json.dumps(data))
    model = c.taggers.register(path)
    sid, key = source_identity(data["tagger_id"])
    post(
        api,
        "/api/tags/model-sources",
        dict(
            source_key=key,
            model_family_key=data["tagger_id"],
            tagger_id=data["tagger_id"],
            display_name="合成来源",
        ),
        status=201,
    )
    created = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=model["fingerprint"],
            vocabulary_pack_version="synthetic-v1",
            policy=p["policy"],
        ),
        status=201,
    )
    assert created["model_source_id"] == sid
    assert (
        next(s for s in api.get("/api/tags/model-sources").json()["items"] if s["source_id"] == sid)[
            "display_name"
        ]
        == "合成来源"
    )


def test_deterministic_migration_preserves_legacy_records_and_query(projected, tmp_path):
    case, concept = projected
    c, api, p, aid, *_ = case
    saved = post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=aid,
            target_key={"concept_id": concept["concept_id"]},
            action="ADD_CONFIRMED",
            expected_target_revision=0,
        ),
    )
    run_worker(c, once=True)
    before_query = query(api, "canonical:test_shape")
    with c.store.read() as tx:
        old_active = c.tag_governance.active(tx)
    legacy_fixture(c.store)
    before = snapshot(c.store)
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "old-backup")
    clones = []
    for name in ["a", "b"]:
        maintenance().restore(tmp_path / "old-backup", tmp_path / name)
        store = Database(tmp_path / name)
        store.initialize()
        assert snapshot(store) == before
        with store.read() as tx:
            clones.append(
                {
                    t: [dict(r) for r in tx.connection.execute(text("SELECT * FROM " + t)).mappings()]
                    for t in D1_TABLES
                    if t != "tag_source_migrations"
                }
            )
            journal = (
                tx.connection.execute(text("SELECT data_json,checksum FROM tag_source_migrations"))
                .mappings()
                .one()
            )
            assert checksum(json.loads(journal["data_json"])) == journal["checksum"]
            assert json.loads(journal["data_json"])["old_active"] == old_active
        store.initialize()
        assert snapshot(store) == before
        store.engine.dispose()
    assert clones[0] == clones[1]
    c.store.initialize()
    assert snapshot(c.store) == before
    assert query(api, "canonical:test_shape")["count"] == before_query["count"] == 1
    state = api.get("/api/tags/source-set-state").json()
    sid = p["model_source_id"]
    expected = checksum(singleton_definition(sid, p["profile_id"]))
    assert state["active_source_set_id"] == expected and state["legacy_profile_id"] == p["profile_id"]
    assert (
        state["projection_id"] == old_active["projection_id"]
        and state["activation_revision"] == old_active["activation_revision"]
    )
    assert state["valid"] and state["publication_available"]
    events = api.get("/api/tags/corrections", params={"asset_id": aid}).json()["items"]
    assert events[0]["event_id"] == saved["event_id"]


def test_empty_active_does_not_activate_registered_drafts(tagged):
    c, api, p, *_ = tagged
    legacy_fixture(c.store)
    before = snapshot(c.store)
    c.store.initialize()
    assert snapshot(c.store) == before
    state = api.get("/api/tags/source-set-state").json()
    assert state["active_source_set_id"] is None and state["members"] == []
    assert (
        api.get("/api/tags/prediction-profiles/" + p["profile_id"]).json()["model_source_id"]
        == p["model_source_id"]
    )


@pytest.mark.parametrize(
    "table", ["tagger_manifests", "tag_prediction_profiles", "tag_vocabularies", "tag_projections"]
)
def test_invalid_legacy_checksum_aborts_without_partial_tables(projected, table):
    case, _ = projected
    c = case[0]
    legacy_fixture(c.store)
    with c.store.write() as tx:
        tx.connection.execute(text("UPDATE " + table + " SET checksum='bad'"))
    before = snapshot(c.store)
    with pytest.raises(RuntimeError, match="SOURCE_MIGRATION_INVALID"):
        c.store.initialize()
    assert c.store.schema_version() == "0013_tag_review" and snapshot(c.store) == before
    with c.store.read() as tx:
        assert not set(D1_TABLES) & set(
            tx.connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars()
        )


def test_migration_interruption_rolls_back_ddl_and_can_retry(projected):
    case, _ = projected
    c = case[0]
    legacy_fixture(c.store)
    before = snapshot(c.store)

    def fail(conn, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO tag_profile_source_links"):
            raise RuntimeError("synthetic migration interruption")

    event.listen(c.store.engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic migration interruption"):
            c.store.initialize()
    finally:
        event.remove(c.store.engine, "before_cursor_execute", fail)
    assert c.store.schema_version() == "0013_tag_review" and snapshot(c.store) == before
    with c.store.read() as tx:
        assert not set(D1_TABLES) & set(
            tx.connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars()
        )
    c.store.initialize()
    assert snapshot(c.store) == before


def test_singleton_publish_updates_authority_and_legacy_mirror_atomically(projected, monkeypatch):
    case, _ = projected
    c, api, p, aid, *_ = case
    with c.store.read() as tx:
        before = c.tags.sources.state(tx)
    original = c.tags.repo.update

    def fail(tx, table, key, row):
        if table == "tag_active":
            raise OSError("synthetic pointer write failure")
        return original(tx, table, key, row)

    monkeypatch.setattr(c.tags.repo, "update", fail)
    with pytest.raises(OSError):
        with c.store.write() as tx:
            c.tags.sources.publish_singleton(
                tx, p["profile_id"], before["projection_id"], before["activation_revision"] + 1
            )
    monkeypatch.setattr(c.tags.repo, "update", original)
    with c.store.read() as tx:
        assert c.tags.sources.state(tx) == before
    with c.store.write() as tx:
        tx.connection.execute(text("UPDATE tag_active SET activation_revision=activation_revision+1"))
    r = api.get("/api/tags/source-set-state")
    assert r.status_code == 503 and r.json()["error"]["code"] == "SOURCE_POINTER_MISMATCH"


def test_duplicate_source_members_cannot_fall_back_to_first_member(projected):
    case, _ = projected
    c, api, p, *_ = case
    definition = singleton_definition(p["model_source_id"], p["profile_id"])
    definition["members"] *= 2
    identity = checksum(definition)
    with c.store.write() as tx:
        c.tags.repo.insert(
            tx,
            "tag_source_sets",
            dict(
                source_set_id=identity,
                definition_json=canonical(definition),
                checksum=identity,
                created_at="synthetic",
            ),
        )
        c.tags.repo.update(tx, "tag_source_active", {"singleton": 1}, {"source_set_id": identity})
    r = api.get("/api/tags/source-set-state")
    assert r.status_code == 503 and r.json()["error"]["code"] == "SOURCE_SET_INVALID"


def test_d1_backup_restore_preserves_sources_and_old_receipts(projected, tmp_path):
    case, _ = projected
    c, api, p, *_ = case
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(Settings(data_dir=tmp_path / "restored", modules={"taxonomy": True}))
    with restored.store.read() as tx:
        assert restored.tags.profile(tx, p["profile_id"])["model_source_id"] == p["model_source_id"]
        assert restored.tags.sources.state(tx)["legacy_profile_id"] == p["profile_id"]
    assert snapshot(restored.store) == snapshot(c.store)
    restored.store.engine.dispose()


def test_old_profile_receipt_replays_without_reinterpretation(tagged):
    c, api, p, *_ = tagged
    body = dict(
        tagger_fingerprint=p["fingerprint"], vocabulary_pack_version="synthetic-v1", policy=p["policy"]
    )
    legacy_result = {
        k: v
        for k, v in p.items()
        if k not in {"model_source_id", "active_source_set_id", "active_in_source_set"}
    }
    c.store.mutate(
        "POST", "/api/tags/prediction-profiles", "legacy-receipt", body, lambda tx: (201, legacy_result)
    )
    legacy_fixture(c.store)
    c.store.initialize()
    replay = post(api, "/api/tags/prediction-profiles", body, "legacy-receipt", 201)
    assert replay == legacy_result and "model_source_id" not in replay
    assert len(api.get("/api/tags/prediction-profiles").json()["items"]) == 1


@pytest.mark.parametrize("replacement", [None, {}, [{}]])
def test_malformed_singleton_is_controlled_not_server_error(projected, replacement):
    case, _ = projected
    c, api, p, *_ = case
    d = singleton_definition(p["model_source_id"], p["profile_id"])
    d["members"] = replacement
    identity = checksum(d)
    with c.store.write() as tx:
        c.tags.repo.insert(
            tx,
            "tag_source_sets",
            dict(
                source_set_id=identity,
                definition_json=canonical(d),
                checksum=identity,
                created_at="synthetic",
            ),
        )
        c.tags.repo.update(tx, "tag_source_active", {"singleton": 1}, {"source_set_id": identity})
    result = api.get("/api/tags/source-set-state")
    assert result.status_code == 503 and result.json()["error"]["code"] == "SOURCE_SET_INVALID"


def test_legacy_singleton_switch_changes_authority_without_rebinding_history(projected):
    from test_auto_tags import queue, selection

    case, _ = projected
    c, api, p, aid, source, path = case
    old_state = api.get("/api/tags/source-set-state").json()
    manifest = json.loads(path.read_text())
    manifest["tagger_id"] = "other-synthetic-family"
    manifest["revision"] = "switch"
    path.write_text(json.dumps(manifest))
    registered = c.taggers.register(path)
    other = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=registered["fingerprint"],
            vocabulary_pack_version=p["vocabulary_version"],
            policy=p["policy"],
        ),
        status=201,
    )
    other_case = (c, api, other, aid, source, path)
    queue(other_case)
    run_worker(c, once=True)
    preview = selection(other_case)
    activation = post(
        api,
        f"/api/tags/prediction-profiles/{other['profile_id']}/activate",
        dict(
            selection_id=preview["selection_id"],
            expected_activation_revision=old_state["activation_revision"],
            confirm_partial=False,
        ),
        status=202,
    )
    run_worker(c, once=True)
    assert api.get("/api/jobs/" + activation["job_id"]).json()["state"] == "SUCCEEDED"
    state = api.get("/api/tags/source-set-state").json()
    assert state["members"] == [dict(source_id=other["model_source_id"], profile_id=other["profile_id"])]
    assert state["active_source_set_id"] != old_state["active_source_set_id"]
    assert (
        api.get("/api/tags/prediction-profiles/" + p["profile_id"]).json()["model_source_id"]
        == p["model_source_id"]
    )
    with c.store.read() as tx:
        assert (
            c.tags.sources.definition(tx, old_state["active_source_set_id"])["members"][0]["profile_id"]
            == p["profile_id"]
        )
        assert not c.tag_governance.settings(tx)["auto_process_new"]
        assert not c.retrieval_plans.repo.rows(tx, "consumptions")
    assert query(api, "canonical:test_shape")["prediction_profile_id"] == other["profile_id"]


def test_self_consistent_hash_cannot_hide_invalid_legacy_identity(tagged):
    from pvi_core.vision.tagging import content_identity

    c, _, p, *_ = tagged
    legacy_fixture(c.store)
    with c.store.write() as tx:
        row = dict(tx.connection.execute(text("SELECT * FROM tagger_manifests")).mappings().first())
        manifest = json.loads(row["manifest_json"])
        manifest["tagger_id"] = ""
        row.update(
            tagger_id="",
            fingerprint=checksum(content_identity(manifest)),
            manifest_json=canonical(manifest),
            checksum=checksum(manifest),
        )
        c.taggers.repo.insert(tx, "tagger_manifests", row)
    before = snapshot(c.store)
    with pytest.raises(RuntimeError, match="SOURCE_MIGRATION_INVALID"):
        c.store.initialize()
    assert c.store.schema_version() == "0013_tag_review" and snapshot(c.store) == before
