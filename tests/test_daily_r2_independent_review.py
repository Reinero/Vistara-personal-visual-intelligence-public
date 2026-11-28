# ruff: noqa: F811
"""Independent R2 adversarial checks; synthetic data only."""

import base64
import json

import pytest
from PIL import Image
from sqlalchemy import text
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_fixed_selections import detail, prepare
from test_source_corrections_d4 import correction
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.bootstrap.container import maintenance
from pvi_core.kernel.types import PVIError

PATH = "/api/tags/corrections/v2/batch"


def batch_preview(case):
    c, api, profiles, ids, *_ = case
    selected, _ = prepare(api, "EXPLICIT_IDS", ids=ids)
    drain(c)
    selected = detail(api, selected)
    command = correction(profiles[0], ids[0])
    for key in ("asset_id", "event_format_version", "expected_target_revision"):
        del command[key]
    response = api.post(
        PATH + "/preview",
        json={
            "selection_id": selected["selection_id"],
            "snapshot_checksum": selected["snapshot_checksum"],
            "expected_selection_revision": selected["revision"],
            "command": command,
        },
    )
    assert response.status_code == 200, response.text
    value = response.json()
    value.pop("eligibility")
    return value


def test_r2_batch_conflict_undo_preserves_new_edits_and_other_source(dual, monkeypatch):
    c, api, profiles, ids, *_ = dual
    predict(dual)
    activate(dual)
    preview = batch_preview(dual)
    later_before_apply = post(api, "/api/tags/corrections/v2", correction(profiles[0], ids[0]))
    saved = post(api, PATH, preview, "review-apply")
    assert saved["success_count"] == 3
    by_id = {item["asset_id"]: item for item in saved["results"]}
    assert by_id[ids[0]]["reason_code"] == "CORRECTION_REVISION_CONFLICT"
    later = post(
        api,
        "/api/tags/corrections/v2",
        {**correction(profiles[0], ids[1]), "expected_target_revision": 1},
    )
    other = post(api, "/api/tags/corrections/v2", correction(profiles[1], ids[2]))
    # Completed receipt and undo must not depend on a transient/expired selection reader.
    monkeypatch.setattr(c.selections, "get", lambda *args: (_ for _ in ()).throw(AssertionError("selection reread")))
    undo_body = {"operation_key": "review-apply", "expected_result_checksum": saved["result_checksum"]}
    undone = post(api, PATH + "/undo", undo_body, "review-undo")
    assert undone["success_count"] == 2
    undone_by_id = {item["asset_id"]: item for item in undone["results"]}
    assert ids[0] not in undone_by_id  # A conflict was never part of the original operation.
    assert undone_by_id[ids[1]]["reason_code"] == "CORRECTION_REVISION_CONFLICT"
    assert post(api, PATH + "/undo", undo_body, "review-undo") == undone
    assert post(api, PATH, preview, "review-apply") == saved
    for aid, expected in ((ids[0], later_before_apply), (ids[1], later), (ids[2], other)):
        history = api.get("/api/tags/corrections/v2", params={"asset_id": aid}).json()["items"]
        assert next(row for row in history if row["event_id"] == expected["event_id"])["can_retract"]
    c.tags.enabled = False
    assert post(api, PATH, preview, "review-apply") == saved
    assert post(api, PATH + "/undo", undo_body, "review-undo") == undone
    resolved = api.post(
        "/api/operations/resolve",
        json={"method": "POST", "path": PATH + "/undo", "idempotency_key": "review-undo"},
    )
    assert resolved.status_code == 200 and resolved.json()["result"] == undone


def test_r2_undo_uses_original_receipt_and_rechecks_hidden_assets(dual):
    c, api, profiles, ids, *_ = dual
    predict(dual)
    activate(dual)
    preview = batch_preview(dual)
    saved = post(api, PATH, preview, "review-hidden-apply")
    assert saved["success_count"] == 4
    with c.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:a"), {"a": ids[0]})
    body = {"operation_key": "review-hidden-apply", "expected_result_checksum": "0" * 64}
    post(api, PATH + "/undo", body, "review-forged-undo", status=409)
    body["expected_result_checksum"] = saved["result_checksum"]
    undone = post(api, PATH + "/undo", body, "review-hidden-undo")
    assert undone["success_count"] == 3
    denied = next(row for row in undone["results"] if row["asset_id"] == ids[0])
    assert denied["outcome"] == "CONFLICT" and denied["reason_code"] == "HIDDEN"


def mixed_definition(**filters):
    query = BrowseFilters(**filters).model_dump(mode="json")
    return {
        "version": 3,
        "name": "独立基础相册",
        "query_schema_version": 3,
        "label_scope": "CONFIRMED",
        "prediction_scope": None,
        "filter_expression": {"ast_version": 1, "tag_source": None, "root": None},
        "library_scope": {"mode": "FIXED_IDS" if query["library_ids"] else "ALL_ENABLED", "ids": query["library_ids"]},
        "include_hidden": False,
        "sort": query["sort"],
        "browse_filters": query,
    }


def test_r2_base_album_survives_disabled_taxonomy_but_preview_checks_favorite_watermark(container, client, source):
    from test_local_browse import setup

    lib = setup(container, client, source)
    container.collections.enabled = True
    assert not container.tags.enabled
    definition = mixed_definition(library_ids=[lib["library_id"]], favorite=True, sort="name_desc")
    preview = client.post("/api/albums/preview", json={"definition": definition})
    assert preview.status_code == 200, preview.text
    aid = client.get("/api/assets").json()["items"][0]["asset_id"]
    post(client, f"/api/assets/{aid}/organization", {"expected_revision": 0, "favorite": True, "note": ""})
    stale = post(client, "/api/albums", {"definition": definition, "preview_token": preview.json()["preview_token"]}, status=409)
    assert stale["error"]["code"] == "ALBUM_PREVIEW_STALE"
    preview = client.post("/api/albums/preview", json={"definition": definition})
    assert preview.status_code == 200, preview.text
    saved = post(client, "/api/albums", {"definition": definition, "preview_token": preview.json()["preview_token"]}, status=201)
    found = client.get(f"/api/albums/{saved['album_id']}/items")
    assert found.status_code == 200 and found.json()["count"] == 1, found.text
    with container.store.write() as tx:
        container.workflows.set_enabled(tx, lib["library_id"], False, lib["revision"])
    unavailable = client.get(f"/api/albums/{saved['album_id']}/items")
    assert unavailable.status_code == 200, unavailable.text
    assert unavailable.json()["count"] == 0 and unavailable.json()["scope_status"] == "SCOPE_UNAVAILABLE"


def test_r2_mixed_query_keeps_same_file_constraints_and_unknown_not_semantics(dual):
    from pathlib import Path

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.read() as tx:
        library = c.assets.libraries(tx)[0]
    root = Path(library["root"])
    (root / "copy").mkdir()
    (root / "copy" / "different.png").write_bytes((root / "one.png").read_bytes())
    Image.new("RGB", (7, 11), "magenta").save(root / "unknown.png")
    with c.store.write() as tx:
        c.workflows.queue(tx, library["library_id"], True)
    drain(c)
    # Refresh publication membership without computing the newly imported image.
    with c.store.write() as tx:
        c.tag_projection.rebuild(tx)
    drain(c)
    query = {
        "filters": {"library_ids": [library["library_id"]], "directory": "copy", "path_text": "one.png", "sort": "name_asc"},
        "filter_query": "raw_tag:test_shape",
        "query_schema_version": 3,
        "label_scope": "PREDICTED",
        "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
    }
    result = api.post("/api/browse/query", json=query)
    assert result.status_code == 200, result.text
    assert result.json()["count"] == 0
    query["filters"] = {"library_ids": [library["library_id"]], "sort": "name_asc"}
    query["filter_query"] = "NOT raw_tag:blue_sky"
    result = api.post("/api/browse/query", json=query)
    assert result.status_code == 200, result.text
    assert result.json()["count"] == 4 and result.json()["unknown_count"] == 1
    assert [row["display_name"] for row in result.json()["items"]] == sorted(row["display_name"] for row in result.json()["items"])


def test_r2_historical_mixed_album_still_requires_new_backup_reader(dual, tmp_path):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    c.collections.enabled = True
    definition = mixed_definition(sort="name_asc")
    preview = api.post("/api/albums/preview", json={"definition": definition})
    assert preview.status_code == 200, preview.text
    saved = post(api, "/api/albums", {"definition": definition, "preview_token": preview.json()["preview_token"]}, status=201)
    old = {k: v for k, v in definition.items() if k != "browse_filters"}
    old.update(version=2, sort="imported_desc", label_scope="PREDICTED", prediction_scope={"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"})
    old["filter_expression"] = api.post("/api/query/normalize", json={"text": "raw_tag:test_shape", "query_schema_version": 3, "label_scope": "PREDICTED", "prediction_scope": old["prediction_scope"]}).json()["expression"]
    preview = api.post("/api/albums/preview", json={"definition": old})
    assert preview.status_code == 200, preview.text
    post(api, f"/api/albums/{saved['album_id']}/update", {"expected_revision": 1, "definition": old, "preview_token": preview.json()["preview_token"]})
    backup = tmp_path / "historical-v3"
    maintenance().backup(c.store, c.settings.data_dir, backup)
    manifest_path = backup / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    assert manifest["format_version"] == 5
    maintenance().restore(backup, tmp_path / "valid-restore")
    manifest["format_version"] = 1
    manifest["schema"] = c.store.schema_version()
    manifest_path.write_text(json.dumps(manifest))
    rejected = tmp_path / "rejected-downgrade"
    with pytest.raises(PVIError) as failure:
        maintenance().restore(backup, rejected)
    assert failure.value.code == "BACKUP_INCOMPATIBLE" and not rejected.exists()


def test_r2_query_cursor_navigation_and_media_share_favorite_watermark(dual):
    from test_browse_navigation import media, nav

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    rule = {
        "filters": {"sort": "name_desc"},
        "filter_query": "raw_tag:test_shape",
        "query_schema_version": 3,
        "label_scope": "PREDICTED",
        "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
    }
    query = api.post("/api/browse/query", json={**rule, "limit": 1})
    assert query.status_code == 200, query.text
    first = query.json()
    aid = first["items"][0]["asset_id"]
    origin = {"kind": "QUERY", **rule}
    current = nav(api, aid, origin)
    assert current["total_count"] == 4 and media(api, current["current"]).status_code == 200
    payload = current["current"]["media_ticket"].split(".")[0]
    decoded = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert decoded["origin"] == {"kind": "QUERY", "uses_tags": True}
    post(api, f"/api/assets/{aid}/organization", {"expected_revision": 0, "favorite": True, "note": ""})
    page = api.post("/api/browse/query", json={**rule, "limit": 1, "cursor": first["next_cursor"]})
    assert page.status_code == 409 and page.json()["error"]["code"] == "CURSOR_STALE"
    nav(api, aid, origin, "NEXT", current["context"], status=409)
    assert media(api, current["current"]).status_code == 409


@pytest.mark.parametrize("controlled", [True, False])
def test_r2_publication_failure_distinguishes_saved_facts_from_transaction_abort(dual, monkeypatch, controlled):
    c, api, *_ = dual
    preview = batch_preview(dual)

    def fail_publish(_tx):
        if controlled:
            raise PVIError("REVIEW_PUBLISH_BLOCKED", "synthetic publish unavailable", 409)
        raise RuntimeError("synthetic unhandled transaction failure")

    monkeypatch.setattr(c.tag_projection, "rebuild", fail_publish)
    if controlled:
        saved = post(api, PATH, preview, "review-publish-error")
        assert saved["success_count"] == 4
        assert saved["rebuild"] == {"projection_status": "BLOCKED", "reason_code": "REVIEW_PUBLISH_BLOCKED"}
        assert post(api, PATH, preview, "review-publish-error") == saved
    else:
        with pytest.raises(RuntimeError, match="synthetic unhandled"):
            post(api, PATH, preview, "review-publish-error")
        assert c.store.resolve("POST", PATH, "review-publish-error")["state"] == "NOT_FOUND"
    with c.store.read() as tx:
        assert len(c.tag_governance.history(tx, all_scopes=True)) == (4 if controlled else 0)
