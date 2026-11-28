# ruff: noqa: F811

import pytest
from sqlalchemy import text
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_fixed_selections import detail, prepare
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.workflows.batch_corrections import PATH


def preview(case, command=None):
    c, api, ps, ids, *_ = case
    selection, _ = prepare(api, "EXPLICIT_IDS", ids=ids[:2])
    drain(c)
    ready = detail(api, selection)
    command = command or dict(
        scope="SOURCE",
        model_source_id=ps[0]["model_source_id"],
        target_key=dict(namespace="synthetic", raw_category="general", raw_tag="test_shape"),
        action="SUPPRESS_PREDICTION",
        context_kind="DRAFT",
        expected_profile_id=ps[0]["profile_id"],
    )
    response = api.post(
        PATH + "/preview",
        json=dict(
            selection_id=ready["selection_id"],
            snapshot_checksum=ready["snapshot_checksum"],
            expected_selection_revision=ready["revision"],
            command=command,
        ),
    )
    assert response.status_code == 200, response.text
    data = response.json()
    data.pop("eligibility")
    return data


def test_scoped_batch_fixed_set_receipt_and_other_source_unchanged(dual):
    c, api, ps, ids, *_ = dual
    predict(dual)
    activate(dual)
    body = preview(dual)
    result = post(api, PATH, body, "scoped-batch")
    assert result["success_count"] == 2
    assert post(api, PATH, body, "scoped-batch") == result
    assert {r["event"]["model_source_id"] for r in result["results"]} == {ps[0]["model_source_id"]}
    with c.store.read() as tx:
        assert len(c.tag_governance.history(tx, all_scopes=True)) == 2
        assert c.selections.get(tx, body["selection_id"])["usage"] is None
    undone = post(
        api,
        PATH + "/undo",
        dict(operation_key="scoped-batch", expected_result_checksum=result["result_checksum"]),
    )
    assert undone["success_count"] == 2
    assert all(r["event"]["action"] == "RETRACT" for r in undone["results"])
    assert api.get("/api/tags/corrections", params={"asset_id": ids[0]}).json()["items"] == []


@pytest.mark.parametrize("fault", ["subset", "duplicate", "hash", "count"])
def test_preview_identity_rejects_expansion_and_rewritten_members(dual, fault):
    c, api, *_ = dual
    body = preview(dual)
    if fault == "subset":
        body["items"].pop()
    elif fault == "duplicate":
        body["items"][1] = body["items"][0]
    elif fault == "hash":
        body["snapshot_checksum"] = "0" * 64
    else:
        body["items"] *= 101
    body["preview_checksum"] = checksum({k: v for k, v in body.items() if k != "preview_checksum"})
    response = api.post(PATH, json=body, headers={"Idempotency-Key": "bad"})
    assert response.status_code in {409, 422}, response.text
    with c.store.read() as tx:
        assert c.tag_governance.history(tx, all_scopes=True) == []


def test_per_item_savepoint_rolls_back_failure_after_event_insert(dual, monkeypatch):
    c, api, *_ = dual
    body = preview(dual)
    original = c.tag_governance.source_corrections.correct
    failed_id = body["items"][0]["asset_id"]

    def fail_after(tx, data, labels=None):
        result = original(tx, data, labels)
        if data["asset_id"] == failed_id:
            raise PVIError("INJECTED_AFTER_EVENT", "synthetic", 409)
        return result

    monkeypatch.setattr(c.tag_governance.source_corrections, "correct", fail_after)
    result = post(api, PATH, body)
    assert result["success_count"] == 1
    with c.store.read() as tx:
        assert c.tag_governance.history(tx, failed_id, all_scopes=True) == []
        assert len(c.tag_governance.history(tx, all_scopes=True)) == 1


def test_known_receipt_survives_disable_and_backup_restore(dual, tmp_path):
    from fastapi.testclient import TestClient

    from pvi_core.bootstrap.container import build, maintenance
    from services.api.app import create_app

    c, api, *_ = dual
    body = preview(dual)
    result = post(api, PATH, body, "saved")
    c.tags.enabled = False
    assert post(api, PATH, body, "saved") == result
    resolved = api.post(
        "/api/operations/resolve", json=dict(method="POST", path=PATH, idempotency_key="saved")
    )
    assert resolved.json()["result"] == result
    post(api, PATH, body, "new", status=503)
    c.tags.enabled = True
    drain(c)
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    restored = build(
        c.settings.model_copy(update={"data_dir": tmp_path / "restored"}), tagger_factory=c.tagging.factory
    )
    try:
        with TestClient(create_app(restored, "test-session")) as other:
            other.headers.update({"Authorization": "Bearer test-session"})
            assert post(other, PATH, body, "saved") == result
            undo = post(
                other,
                PATH + "/undo",
                dict(operation_key="saved", expected_result_checksum=result["result_checksum"]),
            )
            assert undo["success_count"] == 2
    finally:
        restored.store.engine.dispose()


def test_current_hidden_or_changed_file_skips_without_mutating_it(dual):
    c, api, *_ = dual
    body = preview(dual)
    first, second = [row["asset_id"] for row in body["items"]]
    with c.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:a"), {"a": first})
        tx.connection.execute(
            text("UPDATE asset_files SET revision=revision+1 WHERE asset_id=:a"), {"a": second}
        )
    result = post(api, PATH, body)
    assert result["success_count"] == 0
    assert [r["reason_code"] for r in result["results"]] == ["HIDDEN", "FILE_CONTEXT_CHANGED"]


def test_global_concept_add_preserves_legacy_and_undo_conflicts_after_edit(dual):
    c, api, _, ids, *_ = dual
    # GLOBAL facts are usable without an enabled prediction engine.
    c.tagging.enabled = False
    concept = post(api, "/api/tags/concepts", dict(canonical_name="batch fact"), status=201)
    target = {"concept_id": concept["concept_id"]}
    post(
        api,
        "/api/tags/corrections",
        dict(asset_id=ids[0], target_key=target, action="ADD_CONFIRMED", expected_target_revision=0),
    )
    body = preview(dual, dict(scope="GLOBAL", target_key=target, action="ADD_CONFIRMED"))
    result = post(api, PATH, body, "global")
    first = result["results"][0]["event"]
    post(
        api,
        "/api/tags/corrections/v2",
        dict(
            event_format_version=2,
            asset_id=first["asset_id"],
            target_key=target,
            scope="GLOBAL",
            action="ADD_CONFIRMED",
            expected_target_revision=first["revision"],
        ),
    )
    undo = post(
        api, PATH + "/undo", dict(operation_key="global", expected_result_checksum=result["result_checksum"])
    )
    assert undo["success_count"] == 1
    assert undo["results"][0]["reason_code"] == "CORRECTION_REVISION_CONFLICT"
    assert (
        sum(
            e.get("event_format_version", 1) == 1
            for e in api.get("/api/tags/corrections/v2", params={"asset_id": ids[0]}).json()["items"]
        )
        == 1
    )


def test_raw_targets_bind_source_query_and_current_profile_without_inference(dual, monkeypatch):
    c, api, ps, *_ = dual
    predict(dual)
    activate(dual)
    monkeypatch.setattr(c.tagging, "factory", lambda *_: pytest.fail("candidate read must not infer"))
    sid = ps[0]["model_source_id"]
    first = api.get(PATH + "/targets", params={"source_id": sid, "limit": 1}).json()
    assert first["profile_id"] == ps[0]["profile_id"] and first["next_cursor"]
    assert first["items"][0]["target_key"]["namespace"] == "synthetic"
    for params in ({"source_id": ps[1]["model_source_id"]}, {"source_id": sid, "q": "shape"}):
        response = api.get(PATH + "/targets", params={**params, "cursor": first["next_cursor"]})
        assert response.status_code == 409


def test_unmapped_source_concept_rejected_during_preview(dual):
    _, api, *_ = dual
    body = preview(dual)
    body.pop("items")
    body.pop("preview_checksum")
    concept = post(api, "/api/tags/concepts", {"canonical_name": "not mapped"}, status=201)
    body["command"]["target_key"] = {"concept_id": concept["concept_id"]}
    response = api.post(PATH + "/preview", json=body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_CORRECTION_TARGET"
