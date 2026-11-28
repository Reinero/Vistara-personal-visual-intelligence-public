import asyncio
import json

from PIL import Image
from test_agent_transports import connected
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401

from pvi_core.platform.adapters.maintenance import backup, restore
from services.agent.mcp_server import create_server
from services.worker.main import run_worker


def revisions(row):
    return {"expected_revision": row["revision"], "expected_taxonomy_revision": row["taxonomy_revision"]}


def test_model_word_edits_immediately_match_catalogue_and_sidebar(dual):  # noqa: F811
    _, api, profiles, *_ = dual
    predict(dual)
    activate(dual)
    fp = profiles[0]["fingerprint"]
    catalogue = f"/api/tags/predictors/{fp}/catalogue"
    params = {"q": "test_shape", "exact": True, "match_names": True}
    label = api.get(catalogue, params=params).json()["items"][0]["label_id"]
    endpoint = f"/api/tags/predictors/{fp}/candidate-names/{label}"
    pointer = api.get("/api/tags/source-set-state").json()["projection_id"]
    index = {"projection_id": pointer, "q": "武器", "source": "any"}
    for revision, words in enumerate((["武器"], ["持械"], [])):
        post(api, endpoint, {"names": words, "expected_revision": revision})
        for word in ("武器", "持械"):
            exact = api.get(catalogue, params=params | {"q": word}).json()["items"]
            found = api.get("/api/browse/tag-index", params=index | {"q": word}).json()["items"]
            expected = ["test_shape"] if word in words else []
            assert [r["raw_tag"] for r in exact] == expected
            assert [r["raw_tag"] for r in found] == expected
    assert api.get("/api/tags/source-set-state").json()["projection_id"] == pointer


def test_confirmed_raw_name_normalizes_and_retracts(dual):  # noqa: F811
    _, api, profiles, *_ = dual
    predict(dual)
    activate(dual)
    path = f"/api/tags/predictors/{profiles[0]['fingerprint']}"
    item = api.get(path + "/catalogue", params={"q": "test_shape", "exact": True}).json()["items"][0]
    name = "轮廓试词"
    endpoint = path + "/confirmed-name/" + str(item["label_id"])
    post(api, endpoint, {"name": name, "expected_revision": 0})
    mapped = api.get("/api/tags/resolve-name", params={"alias": name}).json()
    assert mapped["status"] == "RAW_RESOLVED" and mapped["raw_targets"] == ["test_shape"]
    rule = {
        "filters": {},
        "query_schema_version": 3,
        "label_scope": "EFFECTIVE",
        "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
    }

    def query(text):
        return api.post("/api/browse/query", json=rule | {"filter_query": text})

    original = query("raw_tag:test_shape").json()
    chinese = query("tag:" + name).json()
    assert chinese["count"] and chinese["items"] == original["items"]
    post(api, endpoint, {"name": None, "expected_revision": 0}, status=409)
    post(api, endpoint, {"name": None, "expected_revision": 1})
    assert query("tag:" + name).status_code == 400
    assert query("raw_tag:test_shape").json()["items"] == original["items"]


def test_user_alias_lifecycle_and_read_only_mcp(dual, monkeypatch, tmp_path):  # noqa: F811
    c, api, _, ids, _, _ = dual
    target = post(api, "/api/tags/concepts", {"canonical_name": "红眼睛", "slug": "red_eyes"}, status=201)
    predict(dual)
    activate(dual)
    ready = api.get("/api/tags/source-set-state").json()["projection_id"]
    request = {"alias": "e\u0301赤瞳", "concept_id": target["concept_id"]}
    preview = api.post("/api/tags/user-aliases/preview", json=request).json()
    assert preview["can_add"] and preview["revision"] == 0
    assert api.get("/api/tags/resolve-name", params={"alias": "é赤瞳"}).json()["status"] == "UNREGISTERED"
    body = request | revisions(preview)
    saved = post(api, "/api/tags/user-aliases", body, "alias-intent", 201)
    assert post(api, "/api/tags/user-aliases", body, "alias-intent", 201) == saved
    assert post(api, "/api/tags/user-aliases", body, "stale", 409)["error"]["code"] == "ALIAS_CONTEXT_CHANGED"
    conflict = post(api, "/api/tags/user-aliases", request | revisions(saved), "existing", 409)
    assert conflict["error"]["code"] == "ALIAS_CONFLICT"
    assert api.get("/api/tags/source-set-state").json()["projection_id"] == ready

    alias = 'tag:"é赤瞳"'
    search = {
        "filters": {},
        "filter_query": alias,
        "query_schema_version": 3,
        "label_scope": "EFFECTIVE",
        "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
    }
    res = api.post("/api/browse/query", json=search).json()
    assert res["canonical_text"] == "canonical:red_eyes" and res["total_count"] == 0

    async def confirm_mcp():
        server = create_server(connected(c, api, monkeypatch), read_only=True)
        assert "pvi_register_library" not in {tool.name for tool in await server.list_tools()}
        resolved = await server.call_tool("pvi_resolve_tag_name", {"request": {"alias": "é赤瞳"}})
        assert json.loads(resolved[0].text)["result"]["matches"][0]["record"] == saved["record"]
        denied = await server.call_tool("pvi_call", {"operation": "add_tag_alias", "body": body})
        assert json.loads(denied[0].text)["error"]["code"] == "READ_ONLY"
        writable = create_server(connected(c, api, monkeypatch))
        replay = await writable.call_tool(
            "pvi_call",
            {
                "operation": "add_tag_alias",
                "body": body,
                "operation_key": "alias-intent",
            },
        )
        assert json.loads(replay[0].text)["result"] == saved

    asyncio.run(confirm_mcp())
    package = tmp_path / "user-alias-backup"
    backup(c.store, c.settings.data_dir, package)
    restored = tmp_path / "restored-alias"
    restore(package, restored)
    from pvi_core.bootstrap.container import build

    reopened = build(c.settings.model_copy(update={"data_dir": restored}))
    try:
        with reopened.store.read() as tx:
            assert (
                reopened.tag_governance.user_aliases.resolve(tx, "é赤瞳")["matches"][0]["record"]
                == saved["record"]
            )
    finally:
        reopened.store.engine.dispose()

    bumped = post(api, "/api/tags/concepts", {"canonical_name": "é赤瞳", "slug": "different"}, status=201)
    ambiguous = api.get("/api/tags/resolve-name", params={"alias": "é赤瞳"}).json()
    assert ambiguous["status"] == "AMBIGUOUS"
    assert {m["concept"]["concept_id"] for m in ambiguous["matches"]} == {
        target["concept_id"],
        bumped["concept_id"],
    }
    assert api.post("/api/browse/query", json=search).json()["error"]["code"] == "AMBIGUOUS_ALIAS"
    path = f"/api/tags/user-aliases/{saved['record']['alias_id']}/retract"
    assert post(api, path, revisions(saved), "old-taxonomy", 409)["error"]["code"] == "ALIAS_CONTEXT_CHANGED"
    receipt = post(api, path, revisions(ambiguous), "retract")
    assert receipt["record"]["retracted_revision"] == 2
    remaining = api.get("/api/tags/resolve-name", params={"alias": "é赤瞳"}).json()
    assert [m["origin"] for m in remaining["matches"]] == ["CATALOGUE"]


def test_complete_manifest_pages_and_unknown_coverage(dual, tagged):  # noqa: F811
    c, api, profiles, _, _, _ = dual
    fp = profiles[0]["fingerprint"]
    path = f"/api/tags/predictors/{fp}/catalogue"
    first = api.get(path, params={"limit": 1, "include_hits": True}).json()
    assert first["coverage"]["status"] == "UNKNOWN" and first["items"][0]["hits"] is None
    predict(dual)
    activate(dual)
    assert api.get(path, params={"cursor": first["next_cursor"], "include_hits": True}).status_code == 409
    ranked = api.get(path, params={"sort": "hits"}).json()
    assert ranked["coverage"]["status"] == "COMPLETE"
    assert [item["hits"] for item in ranked["items"]] == [4, 0]
    assert len(ranked["items"][0]["examples"]) == 3
    assert len({item["label_id"] for item in ranked["items"]}) == ranked["manifest_count"]
    empty = api.get(path, params={"q": "missing_raw_tag", "exact": True}).json()
    assert empty["count"] == 0 and empty["next_cursor"] is None
    Image.new("RGB", (23, 25), "purple").save(tagged[4] / "unprocessed.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, c.assets.libraries(tx)[0]["library_id"], True)
    drain(c)
    partial = api.get(path, params={"sort": "hits"}).json()
    assert partial["coverage"] == {"status": "PARTIAL", "ready_assets": 4, "visible_assets": 5}
    assert partial["items"][0]["hits"] == 4


def test_cache_only_miss_never_infers(dual, monkeypatch):  # noqa: F811
    c, api, profiles, ids, _, _ = dual

    def forbidden(*_args, **_kwargs):
        raise AssertionError("cache-only request attempted to load a predictor")

    monkeypatch.setattr(c.tagging, "factory", forbidden)
    profile = profiles[0]["profile_id"]
    select = api.post(
        "/api/tags/predictions/preview-selection", json={"profile_id": profile, "asset_ids": [ids[0]]}
    ).json()
    run = post(
        api,
        "/api/tags/prediction-runs",
        {
            "selection_id": select["selection_id"],
            "profile_id": profile,
            "expected_catalog_revision": select["catalog_revision"],
            "cache_only": True,
        },
        status=202,
    )
    run_worker(c, once=True)
    rows = api.get(f"/api/tags/prediction-runs/{run['run_id']}/items").json()["items"]
    assert len(rows) == 1 and rows[0]["error_code"] == "PREDICTION_CACHE_MISS"
