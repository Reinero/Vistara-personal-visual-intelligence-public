from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.platform.config import Settings
from services.api.app import create_app
from services.worker.main import run_worker

P = "/api/evaluation/annotation-projects"


def post(api, path, body, key=None, status=200):
    response = api.post(path, json=body, headers={"Idempotency-Key": key or str(uuid4())})
    assert response.status_code == status, response.text
    return response.json()


def prepared(c, api, source):
    with c.store.write() as tx:
        lib = c.assets.register(tx, str(source), "test")
        c.workflows.queue(tx, lib["library_id"])
    run_worker(c, once=True)
    body = {"name": "开发标注", "source": {"library_ids": [lib["library_id"]], "count": 1}}
    created = post(api, P, body, key="create", status=202)
    assert post(api, P, body, key="create", status=202) == created
    run_worker(c, once=True)
    pid = created["project_id"]
    assert api.get(P + "/" + pid).json()["state"] == "DRAFT"
    q = post(
        api,
        P + f"/{pid}/queries",
        {"text": "蓝色画面", "language": "zh", "category": "COLOR", "intent_id": "blue"},
        status=201,
    )
    post(
        api,
        P + f"/{pid}/queries/{q['query_version']}/review",
        {"expected_query_revision": q["revision"], "decision": "ACCEPT"},
    )
    item = api.get(P + f"/{pid}/items").json()["items"][0]
    return pid, q, item, lib


def grade(rev, value=2):
    return {
        "expected_item_revision": rev,
        "decision": "GRADE",
        "grade": value,
        "preview_kind": "THUMBNAIL",
        "view_session_id": "tab1",
    }


def test_full_lifecycle_undo_and_restore(container, client, source, tmp_path):
    pid, q, item, _ = prepared(container, client, source)
    path = P + f"/{pid}"
    first = post(client, path + f"/items/{item['item_id']}/judgments", grade(0), key="grade", status=201)
    assert (
        post(client, path + f"/items/{item['item_id']}/judgments", grade(0), key="grade", status=201) == first
    )
    resolved = client.post(
        "/api/operations/resolve",
        json={
            "method": "POST",
            "path": path + f"/items/{item['item_id']}/judgments",
            "idempotency_key": "grade",
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["result"] == first
    p = client.get(path).json()
    assert p["state"] == "DRAFT" and p["progress"]["graded"] == 1
    p = post(
        client,
        path + "/activate",
        {
            **{k: p[k] for k in ("pool_hash", "query_set_hash", "protocol_version")},
            "expected_revision": p["revision"],
        },
    )
    assert p["state"] == "COMPLETED"
    correction = post(client, path + f"/events/{first['event_id']}/correct", grade(1, 0))
    restored = post(client, path + f"/events/{correction['event_id']}/retract", {"expected_item_revision": 2})
    assert restored["item"]["grade"] == 2
    post(client, path + f"/events/{first['event_id']}/retract", {"expected_item_revision": 3})
    assert client.get(path).json()["state"] == "ACTIVE"
    assert len(client.get(path + f"/items/{item['item_id']}/history").json()["items"]) == 4
    assert client.get(path + "/position?view_session_id=tab1").json()["item_id"] == item["item_id"]
    p = client.get(path).json()
    p = post(client, path + "/archive", {"expected_revision": p["revision"]})
    post(client, path + f"/items/{item['item_id']}/judgments", grade(4), status=409)
    post(client, path + "/restore", {"expected_revision": p["revision"]})
    post(
        client,
        path + "/issues",
        {"issue_id": str(uuid4()), "type": "OTHER", "description": "需要保留的问题"},
        status=201,
    )
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    c = build(Settings(data_dir=tmp_path / "restored"))
    with TestClient(create_app(c, "new")) as api:
        api.headers["Authorization"] = "Bearer new"
        assert api.get(path).json()["progress"]["unjudged"] == 1
        assert api.get(path + "/issues").json()["items"][0]["description"] == "需要保留的问题"
        assert len(api.get(path + f"/items/{item['item_id']}/history").json()["items"]) == 4
        assert (
            post(api, path + f"/items/{item['item_id']}/judgments", grade(0), key="grade", status=201)
            == first
        )
    c.store.engine.dispose()


def test_concurrent_judgments_one_wins(container, client, source):
    pid, _, item, _ = prepared(container, client, source)
    path = P + f"/{pid}/items/{item['item_id']}/judgments"

    def send(n):
        return client.post(path, json=grade(0, n), headers={"Idempotency-Key": str(uuid4())}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, [1, 2]))
    assert sorted(results) == [201, 409]
    assert len(client.get(P + f"/{pid}/items/{item['item_id']}/history").json()["items"]) == 1


def test_query_revision_isolates_labels_and_feedback_atomic(container, client, source):
    pid, q, item, _ = prepared(container, client, source)
    path = P + f"/{pid}"
    body = {
        "issue_id": str(uuid4()),
        "type": "QUERY_AMBIGUOUS",
        "description": "需确认颜色",
        "query_version": q["query_version"],
        "skip": {"item_id": item["item_id"], "expected_item_revision": 0},
    }
    result = post(client, path + "/issues", body, status=201)
    assert result["judgment"]["item"]["state"] == "SKIPPED"
    assert client.get(path).json()["progress"]["graded"] == 0
    bad = {**body, "issue_id": str(uuid4())}
    post(client, path + "/issues", bad, status=409)
    assert len(client.get(path + "/issues").json()["items"]) == 1
    iid = result["issue"]["issue_id"]
    post(
        client,
        path + f"/issues/{iid}/comments",
        {"expected_issue_revision": 1, "text": "补充：背景还是主体？"},
        status=201,
    )
    post(
        client,
        path + f"/issues/{iid}/review",
        {"expected_issue_revision": 2, "action": "RESOLVE", "resolution": "按整个画面主色判断"},
    )
    post(
        client,
        path + f"/issues/{iid}/review",
        {"expected_issue_revision": 3, "action": "REOPEN", "resolution": "重新检查"},
    )
    revised = post(
        client,
        path + f"/queries/{q['query_version']}/revise",
        {
            "text": "以蓝色为主的画面",
            "language": "zh",
            "category": "COLOR",
            "intent_id": "blue",
            "expected_query_revision": 2,
        },
        status=201,
    )
    assert revised["query_version"] != q["query_version"]
    assert client.get(path + "/items").json()["items"][0]["state"] == "UNJUDGED"
    assert len(client.get(path + f"/items/{item['item_id']}/history").json()["items"]) == 1


def test_disabled_test_and_hidden_asset_fail_closed(container, client, source):
    pid, _, item, lib = prepared(container, client, source)
    path = P + f"/{pid}"
    post(
        client,
        P,
        {"name": "test", "purpose": "TEST", "source": {"library_ids": [lib["library_id"]], "count": 1}},
        status=503,
    )
    with container.store.write() as tx:
        container.workflows.set_enabled(tx, lib["library_id"], False, lib["revision"])
    assert client.get(path).json()["progress"]["blocked"] == 1
    post(client, path + f"/items/{item['item_id']}/judgments", grade(0), status=409)
    post(
        client,
        path + f"/items/{item['item_id']}/judgments",
        {
            "expected_item_revision": 0,
            "decision": "SKIP",
            "skip_reason": "IMAGE_UNAVAILABLE",
            "preview_kind": "NONE",
        },
        status=201,
    )
    container.annotations.enabled = False
    assert client.get(path).status_code == 503
    assert client.get("/api/libraries").status_code == 200


def test_cancel_prepare_retry_and_cursor_revision(container, client, source):
    pid, q, item, lib = prepared(container, client, source)
    created = post(
        client, P, {"name": "cancel", "source": {"library_ids": [lib["library_id"]], "count": 1}}, status=202
    )
    with container.store.write() as tx:
        container.jobs.cancel(tx, created["job_id"])
    p = client.get(P + "/" + created["project_id"]).json()
    assert p["state"] == "PREPARE_FAILED"
    post(client, P + f"/{p['project_id']}/retry-prepare", {"expected_revision": p["revision"]}, status=202)
    run_worker(container, once=True)
    assert client.get(P + f"/{p['project_id']}").json()["state"] == "DRAFT"
    assert client.get(P + f"/{pid}/items?cursor=bad").status_code == 400
    post(client, P + f"/{pid}/items/{item['item_id']}/judgments", {**grade(0), "grade": True}, status=422)


def test_prepare_transaction_failure_and_disabled_worker(container, client, source, monkeypatch):
    pid, q, item, lib = prepared(container, client, source)
    with container.store.read() as tx:
        pool = container.annotations.pool(tx, pid)
    container.annotations.templates["fixture"] = {
        "name": "fixture",
        "version": "1",
        "assets": [{"asset_id": a["asset_id"], "sha256": a["asset_sha256"]} for a in pool],
        "queries": [{"text": "test", "language": "en", "intent_id": "test"}],
    }
    created = post(
        client,
        P,
        {"name": "failure", "source": {"template_id": "fixture", "template_version": "1"}},
        status=202,
    )
    add = container.annotations.add_query

    def crash(*args, **kwargs):
        add(*args, **kwargs)
        raise OSError("simulated interruption before project publication")

    monkeypatch.setattr(container.annotations, "add_query", crash)
    run_worker(container, once=True)
    p = client.get(P + f"/{created['project_id']}").json()
    assert p["state"] == "PREPARE_FAILED"
    assert client.get(P + f"/{p['project_id']}/queries").json()["items"] == []
    monkeypatch.setattr(container.annotations, "add_query", add)
    post(client, f"/api/jobs/{created['job_id']}/retry", {}, status=202)
    run_worker(container, once=True)
    assert client.get(P + f"/{p['project_id']}").json()["state"] == "DRAFT"
    assert len(client.get(P + f"/{p['project_id']}/queries").json()["items"]) == 1
    queued = post(
        client,
        P,
        {"name": "disabled", "source": {"library_ids": [lib["library_id"]], "count": 1}},
        status=202,
    )
    container.annotations.enabled = False
    run_worker(container, once=True)
    with container.store.read() as tx:
        assert container.jobs.get(tx, queued["job_id"])["state"] == "CANCELLED"


def test_issue_resolution_history_is_not_overwritten(container, client, source):
    pid, _, _, _ = prepared(container, client, source)
    path = P + f"/{pid}"
    issue = post(
        client,
        path + "/issues",
        {"issue_id": str(uuid4()), "type": "OTHER", "description": "需要审计"},
        status=201,
    )["issue"]
    iid = issue["issue_id"]
    post(
        client,
        path + f"/issues/{iid}/review",
        {"expected_issue_revision": 1, "action": "RESOLVE", "resolution": "首次处理依据"},
    )
    post(
        client,
        path + f"/issues/{iid}/review",
        {"expected_issue_revision": 2, "action": "REOPEN", "resolution": "发现新证据"},
    )
    response = client.get(path + f"/issues/{iid}/history")
    assert response.status_code == 200, response.text
    history = response.json()["items"]
    assert [r["data"]["resolution"] for r in history if "resolution" in r["data"]] == [
        "发现新证据",
        "首次处理依据",
    ]


@pytest.mark.parametrize("fault", ["missing_thumbnail", "corrupt_thumbnail", "changed_original"])
def test_invalid_preview_cannot_be_graded_but_can_be_skipped(container, client, source, fault):
    pid, _, item, _ = prepared(container, client, source)
    path = P + f"/{pid}/items/{item['item_id']}/judgments"
    with container.store.read() as tx:
        ref = container.assets.detail(tx, item["asset_id"])["thumbnail_ref"]
    thumb = container.settings.data_dir / "thumbnails" / ref
    body = grade(0)
    if fault == "missing_thumbnail":
        thumb.unlink()
    elif fault == "corrupt_thumbnail":
        thumb.write_bytes(b"not an image")
    else:
        Image.new("RGB", (80, 60), "red").save(source / "blue.png")
        body["preview_kind"] = "ORIGINAL"
    response = client.post(path, json=body, headers={"Idempotency-Key": "bad-preview"})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "PREVIEW_NOT_AVAILABLE"
    assert client.get(P + f"/{pid}/items/{item['item_id']}/history").json()["items"] == []
    post(
        client,
        path,
        {
            "expected_item_revision": 0,
            "decision": "SKIP",
            "skip_reason": "IMAGE_UNAVAILABLE",
            "preview_kind": "NONE",
        },
        status=201,
    )


def test_grade_receipt_replay_precedes_preview_revalidation(container, client, source):
    pid, _, item, _ = prepared(container, client, source)
    path = P + f"/{pid}/items/{item['item_id']}/judgments"
    first = post(client, path, grade(0), key="saved", status=201)
    with container.store.read() as tx:
        ref = container.assets.detail(tx, item["asset_id"])["thumbnail_ref"]
    (container.settings.data_dir / "thumbnails" / ref).unlink()
    assert post(client, path, grade(0), key="saved", status=201) == first


def test_correction_retraction_rejects_stale_tab_and_replays_exactly(container, client, source):
    pid, _, item, _ = prepared(container, client, source)
    base = P + f"/{pid}"
    first = post(client, base + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    corrected = post(client, base + f"/events/{first['event_id']}/correct", grade(1, 0))
    post(client, base + f"/events/{first['event_id']}/retract", {"expected_item_revision": 1}, status=409)
    post(client, base + f"/events/{first['event_id']}/correct", grade(2, 1), status=409)
    undone = post(
        client, base + f"/events/{corrected['event_id']}/retract", {"expected_item_revision": 2}, key="undo"
    )
    assert (
        post(
            client,
            base + f"/events/{corrected['event_id']}/retract",
            {"expected_item_revision": 2},
            key="undo",
        )
        == undone
    )
    assert undone["item"]["grade"] == 2 and undone["item"]["revision"] == 3


def test_concurrent_same_key_commit_during_preview_replays_success(container, client, source, monkeypatch):
    import threading

    pid, _, item, _ = prepared(container, client, source)
    path = P + f"/{pid}/items/{item['item_id']}/judgments"
    reached, release = threading.Event(), threading.Event()
    original = container.annotations.verify_preview
    call_lock = threading.Lock()
    calls = 0

    def pause_first(*args, **kwargs):
        nonlocal calls
        with call_lock:
            calls += 1
            first = calls == 1
        if first:
            reached.set()
            assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(container.annotations, "verify_preview", pause_first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(
            lambda: client.post(path, json=grade(0), headers={"Idempotency-Key": "interleaved"})
        )
        assert reached.wait(5)
        try:
            fast = client.post(path, json=grade(0), headers={"Idempotency-Key": "interleaved"})
        finally:
            release.set()
        delayed = slow.result(timeout=10)
    assert fast.status_code == 201 and delayed.status_code == 201
    assert delayed.json() == fast.json()
    assert len(client.get(P + f"/{pid}/items/{item['item_id']}/history").json()["items"]) == 1
