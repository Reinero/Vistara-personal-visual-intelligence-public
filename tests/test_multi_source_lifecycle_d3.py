# ruff: noqa: F811
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_multi_source_queries_d3 import album_definition, scope, search
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401
from test_tag_projection import projected  # noqa: F401


def test_old_projection_requires_explicit_rebuild_for_v3(projected):
    case, _ = projected
    c, api, *_ = case
    request = dict(
        tag_query="canonical:test_shape",
        query_schema_version=3,
        label_scope="PREDICTED",
        prediction_scope=scope(),
    )
    r = api.post("/api/search/tags", json=request)
    assert r.status_code == 503 and r.json()["error"]["code"] == "TAG_PROJECTION_PENDING"
    before = api.get("/api/tags/source-set-state").json()
    post(api, "/api/tags/projections/rebuild", {}, status=202)
    drain(c)
    after = api.get("/api/tags/source-set-state").json()
    assert before["activation_revision"] == after["activation_revision"]
    assert before["active_source_set_id"] == after["active_source_set_id"]
    assert search(api, "canonical:test_shape")["count"] == 1


def test_cross_source_conflicts_human_override_and_global_suppression(dual):
    c, api, ps, ids, *_ = dual
    predict(dual)
    concepts = [
        post(
            api, "/api/tags/concepts", dict(canonical_name=n, slug=n, type="general", aliases=[]), status=201
        )
        for n in ("choice_a", "choice_b")
    ]
    profiles = []
    for i, p in enumerate(ps):
        with c.store.read() as tx:
            model = c.taggers.manifest(tx, p["fingerprint"])
        post(
            api,
            "/api/tags/vocabularies",
            dict(
                version=f"d3-{i}",
                namespace="synthetic",
                label_manifest_hash=model["labels"]["sha256"],
                mappings={"1": concepts[i]["concept_id"]},
            ),
            status=201,
        )
        profiles.append(
            post(
                api,
                "/api/tags/prediction-profiles",
                dict(
                    tagger_fingerprint=p["fingerprint"], vocabulary_pack_version=f"d3-{i}", policy=p["policy"]
                ),
                status=201,
            )
        )
    target = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            conflict_groups=[[x["concept_id"] for x in concepts]],
            members=[dict(source_id=p["model_source_id"], profile_id=p["profile_id"]) for p in profiles],
        ),
        status=201,
    )
    activate(dual, target["source_set_id"])
    result = search(api, "NOT canonical:choice_a")
    assert result["count"] == 0 and result["unknown_count"] == result["conflict_count"] == 4
    result = search(api, "canonical:choice_a", prediction=scope([ps[0]["model_source_id"]]))
    assert result["count"] == 0 and result["unknown_count"] == 4
    post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=ids[0],
            target_key={"concept_id": concepts[0]["concept_id"]},
            action="ADD_CONFIRMED",
            expected_target_revision=0,
        ),
    )
    drain(c)
    assert search(api, "canonical:choice_a", label="EFFECTIVE")["count"] == 1
    assert search(api, "canonical:choice_a", label="CONFIRMED")["count"] == 1
    assert search(api, "canonical:choice_a")["count"] == 0
    post(
        api,
        "/api/tags/corrections",
        dict(
            asset_id=ids[0],
            target_key={"concept_id": concepts[0]["concept_id"]},
            action="SUPPRESS_PREDICTION",
            expected_target_revision=1,
        ),
    )
    drain(c)
    assert search(api, "canonical:choice_b")["count"] == 1


def test_old_album_explicit_upgrade_preserves_rule_and_uses_last_singleton(dual):
    c, api, ps, *_ = dual
    c.collections.enabled = True
    predict(dual)
    one = post(
        api,
        "/api/tags/source-sets",
        dict(
            format_version=1,
            aggregation_version=1,
            conflict_groups=[],
            members=[dict(source_id=ps[1]["model_source_id"], profile_id=ps[1]["profile_id"])],
        ),
        status=201,
    )["source_set_id"]
    activate(dual, one)
    old = album_definition(api, None)
    old.update(version=1, query_schema_version=2, label_scope="EFFECTIVE")
    old.pop("prediction_scope")
    token = api.post("/api/albums/preview", json={"definition": old}).json()["preview_token"]
    album = post(api, "/api/albums", dict(definition=old, preview_token=token), status=201)
    activate(dual)
    detail = api.get(f"/api/albums/{album['album_id']}").json()
    assert detail["definition"] == old and detail["compatibility_state"] == "NEEDS_SCOPE_UPGRADE"
    assert detail["scope_upgrade_suggestion"]["source_id"] == ps[1]["model_source_id"]
    new = {
        **old,
        "version": 2,
        "query_schema_version": 3,
        "prediction_scope": detail["scope_upgrade_suggestion"]["prediction_scope"],
    }
    token = api.post("/api/albums/preview", json={"definition": new}).json()["preview_token"]
    changed = post(
        api,
        f"/api/albums/{album['album_id']}/update",
        dict(definition=new, preview_token=token, expected_revision=1),
    )
    assert changed["revision"] == 2 and changed["definition"]["filter_expression"] == old["filter_expression"]
    assert api.get(f"/api/albums/{album['album_id']}/items").json()["count"] == 4
    post(
        api,
        f"/api/albums/{album['album_id']}/update",
        dict(definition=new, preview_token=token, expected_revision=1),
        status=409,
    )


def test_registry_changes_after_query_rejects_mixed_generation(dual, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)

    def change(_):
        with c.store.write() as tx:
            c.store.bump(tx, "source_registry")

    monkeypatch.setattr(c.evaluation_workflows, "record_development_searches", change)
    r = api.post(
        "/api/search/tags",
        json=dict(
            tag_query="raw_tag:test_shape",
            query_schema_version=3,
            label_scope="PREDICTED",
            prediction_scope=scope(),
        ),
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "QUERY_CONTEXT_CHANGED"


def test_album_v2_backup_restore_preserves_scope_and_results(dual, tmp_path):
    from pvi_core.bootstrap.container import build, maintenance
    from pvi_core.platform.config import Settings

    c, api, *_ = dual
    c.collections.enabled = True
    predict(dual)
    activate(dual)
    definition = album_definition(api, scope(support="ALL"))
    token = api.post("/api/albums/preview", json={"definition": definition}).json()["preview_token"]
    saved = post(api, "/api/albums", dict(definition=definition, preview_token=token), status=201)
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(
        Settings(data_dir=tmp_path / "restored", modules={"taxonomy": True, "collections": True})
    )
    try:
        result = restored.albums.items(saved["album_id"])
        assert result["count"] == 4 and result["prediction_scope"] == scope(support="ALL")
    finally:
        restored.store.engine.dispose()


def test_hybrid_hard_all_cannot_be_broadened_by_soft_any_evidence(dual):
    from test_auto_tags import queue

    c, api, ps, ids, *_ = dual
    queue((c, api, ps[0], ids[0]))
    drain(c)
    activate(dual, partial=True)
    response = api.post(
        "/api/search/hybrid",
        json=dict(
            tag_query="raw_tag:test_shape OR NOT user:hidden",
            filter_query="raw_tag:test_shape",
            query_schema_version=3,
            label_scope="PREDICTED",
            prediction_scope=scope(support="ALL"),
        ),
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["results"] == []
    assert result["filter_unknown_count"] == 4
    assert result["source_coverage"]["total_pairs"] == 8
    assert result["source_coverage"]["ready_pairs"] == 1


def test_four_asset_synthetic_warm_query_budget(dual):
    import time

    _, api, *_ = dual
    predict(dual)
    activate(dual)
    search(api)
    elapsed = []
    for _ in range(20):
        start = time.perf_counter()
        assert search(api, prediction=scope(support="ALL"))["count"] == 4
        elapsed.append(time.perf_counter() - start)
    p95 = sorted(elapsed)[18]
    print(f"D3_SYNTHETIC_WARM assets=4 sources=2 labels_per_source=2 samples=20 p95_seconds={p95:.6f}")
    assert p95 <= 3
