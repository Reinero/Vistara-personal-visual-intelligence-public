# ruff: noqa: F811
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from test_annotations_api import P as DEV
from test_annotations_api import grade, post
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import opened, registered, sealed  # noqa: F401

from pvi_core.evaluation.sealed_collection import PlanAnnotations
from scripts.register_retrieval_source import record_bundle_history


def ready(sealed):
    c, api, _, _, _, _ = sealed
    _, plan = registered(sealed)
    opened(api, plan)
    root = f"/api/evaluation/retrieval-plans/{plan['plan_id']}/collection"
    overview = api.get(root).json()
    q = overview["queries"][0]
    item = api.get(root + "/items").json()["items"][0]
    return c, api, plan, root, q, item


def confirm(api, root, q, decision="CONFIRM", revision=0):
    return post(
        api,
        root + f"/queries/{q['query_version']}/confirm",
        {"expected_confirmation_revision": revision, "decision": decision, "note": "人工核对语义"},
    )


def freeze(api, root):
    p = api.get(root).json()["project"]
    return post(
        api, root + "/snapshots", {"expected_annotation_revision": p["annotation_revision"]}, status=201
    )


def test_query_confirmation_grade_resume_correct_retract_and_immutable_snapshot(sealed):
    c, api, plan, root, q, item = ready(sealed)
    assert not q["human_confirmed"]
    post(api, root + f"/items/{item['item_id']}/judgments", grade(0), status=409)
    confirm(api, root, q)
    saved = post(api, root + f"/items/{item['item_id']}/judgments", grade(0), "grade-once", 201)
    assert post(api, root + f"/items/{item['item_id']}/judgments", grade(0), "grade-once", 201) == saved
    assert api.get(root + "/position?view_session_id=tab1").json()["item_id"] == item["item_id"]
    assert api.get(root).json()["project"]["state"] == "COMPLETED"
    snap = freeze(api, root)
    assert snap["purpose"] == "TEST" and snap["validity"] == "CURRENT" and snap["release_gate"] == "NOT_RUN"
    with c.store.read() as tx:
        original = c.annotations.one(tx, "snapshots", snapshot_id=snap["snapshot_id"])
    corrected = post(api, root + f"/events/{saved['event_id']}/correct", grade(1, 0))
    assert api.get(root + f"/snapshots/{snap['snapshot_id']}").json()["validity"] == "STALE"
    undone = post(api, root + f"/events/{corrected['event_id']}/retract", {"expected_item_revision": 2})
    assert undone["item"]["grade"] == 2
    post(api, root + f"/events/{saved['event_id']}/retract", {"expected_item_revision": 3})
    assert api.get(root).json()["project"]["state"] == "SEALED_READY"
    assert api.get(root).json()["project"]["progress"]["unjudged"] == 1
    with c.store.read() as tx:
        assert c.annotations.one(tx, "snapshots", snapshot_id=snap["snapshot_id"]) == original
    assert len(api.get(root + f"/items/{item['item_id']}/history").json()["items"]) == 4
    assert api.get(DEV + f"/{saved['item']['project_id']}/items").status_code == 404
    assert api.get(DEV + f"/{saved['item']['project_id']}/snapshots").status_code == 404
    post(api, f"/api/evaluation/retrieval-plans/{plan['plan_id']}/run", {}, status=503)


def test_feedback_skip_semantic_stop_is_permanent_and_snapshot_blocks(sealed):
    c, api, plan, root, q, item = ready(sealed)
    confirm(api, root, q)
    issue = post(
        api,
        root + "/issues",
        {
            "issue_id": str(uuid4()),
            "type": "QUERY_AMBIGUOUS",
            "description": "需要澄清",
            "query_version": q["query_version"],
            "asset_id": item["asset_id"],
            "skip": {"item_id": item["item_id"], "expected_item_revision": 0},
        },
        status=201,
    )["issue"]
    p = api.get(root).json()["project"]
    assert p["progress"]["skipped"] == 1 and p["progress"]["graded"] == 0
    post(api, root + "/snapshots", {"expected_annotation_revision": p["annotation_revision"]}, status=409)
    post(
        api,
        root + f"/issues/{issue['issue_id']}/comments",
        {"expected_issue_revision": 1, "text": "补充核验"},
        status=201,
    )
    post(
        api,
        root + f"/issues/{issue['issue_id']}/review",
        {
            "expected_issue_revision": 2,
            "action": "RESOLVE",
            "resolution": "语义必须改变",
            "query_resolution": "REQUIRES_NEW_VERSION",
        },
    )
    post(
        api,
        root + f"/issues/{issue['issue_id']}/review",
        {
            "expected_issue_revision": 3,
            "action": "DISMISS",
            "resolution": "不能借关闭恢复",
            "query_resolution": "CONFIRM_ORIGINAL",
        },
    )
    assert api.get(root).json()["project"]["stopped"]
    current = api.get(root + f"/items/{item['item_id']}").json()
    post(api, root + f"/events/{current['current_effective_event_id']}/correct", grade(1), status=409)
    assert len(api.get(root + f"/issues/{issue['issue_id']}/history").json()["items"]) == 4
    with c.store.read() as tx:
        assert c.retrieval_plans.repo.rows(tx, "batch_uses", plan_id=plan["plan_id"])


def test_atomic_issue_skip_conflict_rolls_back_issue(sealed):
    _, api, _, root, q, item = ready(sealed)
    confirm(api, root, q)
    post(api, root + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    post(
        api,
        root + "/issues",
        {
            "issue_id": str(uuid4()),
            "type": "OTHER",
            "description": "陈旧跳过",
            "skip": {"item_id": item["item_id"], "expected_item_revision": 0},
        },
        status=409,
    )
    assert api.get(root).json()["issues"] == []


def test_two_tabs_conflict_and_cross_project_identity_cannot_escape(sealed):
    c, api, _, root, q, item = ready(sealed)
    confirm(api, root, q)

    def save(value):
        return api.post(
            root + f"/items/{item['item_id']}/judgments",
            json=grade(0, value),
            headers={"Idempotency-Key": str(uuid4())},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, [0, 2]))
    assert sorted(r.status_code for r in results) == [201, 409]
    with c.store.read() as tx:
        dev_item = c.annotations.repo.rows(tx, "items", project_id=sealed[3])[0]
    assert api.get(root + f"/items/{dev_item['item_id']}").status_code == 404
    assert api.get(root + f"/items?query_version={dev_item['query_version']}").status_code == 404
    post(
        api,
        root + f"/queries/{q['query_version']}/confirm",
        {"expected_confirmation_revision": 0, "decision": "CONFIRM"},
        status=409,
    )


def test_receipt_replay_and_resolve_reauthorize_after_historical_exposure(sealed):
    c, api, _, root, q, item = ready(sealed)
    confirm(api, root, q)
    path = root + f"/items/{item['item_id']}/judgments"
    post(api, path, grade(0), "saved", 201)
    record_bundle_history(c, {"queries": [{**sealed[4][0], "split": "test"}], "rankings": {}})
    response = api.post(path, json=grade(0), headers={"Idempotency-Key": "saved"})
    assert response.status_code == 409 and q["text"] not in response.text
    response = api.post(
        "/api/operations/resolve", json={"method": "POST", "path": path, "idempotency_key": "saved"}
    )
    assert response.status_code == 409 and q["text"] not in response.text


def test_label_change_during_freeze_and_disk_failure_preserve_atomicity(sealed, monkeypatch):
    c, api, plan, root, q, item = ready(sealed)
    confirm(api, root, q)
    saved = post(api, root + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    original = PlanAnnotations.freeze_preflight

    def race(self, data):
        proof = original(self, data)
        post(api, root + f"/events/{saved['event_id']}/correct", grade(1, 1))
        return proof

    monkeypatch.setattr(PlanAnnotations, "freeze_preflight", race)
    p = api.get(root).json()["project"]
    post(api, root + "/snapshots", {"expected_annotation_revision": p["annotation_revision"]}, status=409)
    assert api.get(root).json()["snapshots"] == []
    monkeypatch.setattr(PlanAnnotations, "freeze_preflight", original)
    insert = c.annotations.repo.insert

    def fail(tx, table, values):
        insert(tx, table, values)
        if table == "snapshots":
            raise OSError("injected write failure")

    monkeypatch.setattr(c.annotations.repo, "insert", fail)
    with pytest.raises(OSError):
        freeze(api, root)
    assert api.get(root).json()["snapshots"] == []
    monkeypatch.setattr(c.annotations.repo, "insert", insert)
    snap = freeze(api, root)
    assert snap["validity"] == "CURRENT"
    with c.store.read() as tx:
        frozen = json.loads(c.annotations.one(tx, "snapshots", snapshot_id=snap["snapshot_id"])["data_json"])
        assert (
            frozen["plan_id"] == plan["plan_id"]
            and frozen["qrels"][q["query_version"]][item["asset_id"]] == 1
        )
