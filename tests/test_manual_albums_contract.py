"""Production HTTP/SQL bindings of B23 business scenarios (synthetic images only)."""

import pytest
from PIL import Image
from sqlalchemy import text
from test_annotations_api import post
from test_fixed_selections import detail, prepare
from test_local_browse import browse, setup

from services.worker.main import run_worker


def pool(c, api, source, count=2):
    if count > 1:
        Image.new("RGB", (25, 25), "red").save(source / "red.png")
    if count > 2:
        Image.new("RGB", (25, 25), "green").save(source / "green.png")
    setup(c, api, source)
    return [r["asset_id"] for r in browse(api)["items"]]


def album(api, name="album"):
    return post(api, "/api/manual-albums", {"manual_album_schema_version": 1, "name": name}, status=201)


def album_get(api, value):
    response = api.get("/api/manual-albums/" + value["album_id"])
    assert response.status_code == 200, response.text
    return response.json()


def select(c, api, ids=None):
    selection, _ = prepare(api, "EXPLICIT_IDS" if ids is not None else "ALL_MATCHING", ids=ids)
    run_worker(c, once=True)
    result = detail(api, selection)
    assert result["state"] == "READY", result
    return result


def members(api, value, visibility="ALL_IDENTITIES", **params):
    response = api.get(
        "/api/manual-albums/" + value["album_id"] + "/members", params={"visibility": visibility} | params
    )
    assert response.status_code == 200, response.text
    return response.json()


def member_select(c, api, value, ids=None, scope=None, **overrides):
    current = album_get(api, value)
    page = members(api, value)
    body = {
        "selection_schema_version": 2,
        "expected_revision": current["revision"],
        "scope": scope or ("EXPLICIT_IDS" if ids else "ALL_MEMBERS"),
        "visibility": "ALL_IDENTITIES",
        "asset_ids": ids or [],
        "page_cursor": None,
        "page_limit": 50,
        "expected_store_id": page["store_id"],
        "expected_catalog_revision": page["catalog_revision"],
    } | overrides
    selection = post(api, "/api/manual-albums/" + value["album_id"] + "/member-selection", body, status=202)
    run_worker(c, once=True)
    result = detail(api, selection)
    assert result["state"] == "READY", result
    return result


def accept(api, value, selection, operation="ADD", status=202):
    current = album_get(api, value)
    return post(
        api,
        "/api/manual-member-batches",
        {
            "member_batch_schema_version": 1,
            "album_id": value["album_id"],
            "expected_album_revision": current["revision"],
            "selection_id": selection["selection_id"],
            "snapshot_checksum": selection["snapshot_checksum"],
            "expected_selection_revision": selection["revision"],
            "operation": operation,
        },
        status=status,
    )


def batch_get(api, value):
    response = api.get("/api/manual-member-batches/" + value["batch_id"])
    assert response.status_code == 200, response.text
    return response.json()


def batch_control(api, value, action, **overrides):
    current = batch_get(api, value)
    return post(
        api,
        "/api/manual-member-batches/" + value["batch_id"] + "/" + action,
        {
            "expected_revision": current["revision"],
            "expected_attempt_id": current["latest_attempt_id"],
            "expected_album_revision": current["current_album_revision"],
        }
        | overrides,
    )


def album_control(api, value, action, **body):
    current = album_get(api, value)
    return post(
        api,
        "/api/manual-albums/" + value["album_id"] + "/" + action,
        {"expected_revision": current["revision"]} | body,
    )


def filled(c, api, source, count=2):
    ids = pool(c, api, source, count)
    value = album(api)
    batch = accept(api, value, select(c, api))
    run_worker(c, once=True)
    assert batch_get(api, batch)["state"] == "SUCCEEDED"
    return value, ids


def test_b23_01_add_deduplicates_real_file_copies(container, client, source):
    (source / "copy.png").write_bytes((source / "blue.png").read_bytes())
    value, ids = filled(container, client, source)
    current = album_get(client, value)
    assert current["member_count"] == current["visible_count"] == 2 and current["revision"] == 3
    assert {m["asset_id"] for m in members(client, value)["items"]} == set(ids)
    assert current["kind"] == "MANUAL"
    scope = {"area": "mine", "album": value["album_id"],
             "filters": {"sort_keys": ["name_desc"], "group_by": "format"}}
    response = client.post("/api/browse/gallery-scope", json=scope)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert {item["asset_id"] for item in items} == set(ids)
    assert {item["group_label"] for item in items} == {"PNG"}
    names = [item["display_name"] for item in items]
    assert names == sorted(names, key=str.casefold, reverse=True)


def test_b23_02_existing_no_change_and_03_cas_before_no_change(container, client, source):
    value, ids = filled(container, client, source)
    before = album_get(client, value)
    batch = accept(client, value, select(container, client))
    run_worker(container, once=True)
    assert batch_get(client, batch)["counts"]["no_change"] == 2
    assert album_get(client, value)["revision"] == before["revision"]
    changed = album_control(client, value, "rename", name="renamed")
    stale = client.post(
        "/api/manual-albums/" + value["album_id"] + "/rename",
        json={"expected_revision": before["revision"], "name": "renamed"},
        headers={"Idempotency-Key": "stale"},
    )
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "ALBUM_REVISION_CONFLICT"
    unchanged = album_control(client, value, "rename", name="renamed")
    assert not unchanged["operation_receipt"]["changed"] and unchanged["revision"] == changed["revision"]


def test_b23_05_active_batch_blocks_album_writes_and_second_accept(container, client, source):
    pool(container, client, source)
    value = album(client)
    selection = select(container, client)
    batch = accept(client, value, selection)
    for action, extra in [
        ("rename", {"name": "new"}),
        ("archive", {}),
        ("restore", {}),
        ("move-member", {"asset_id": "unknown", "before_asset_id": None}),
    ]:
        response = client.post(
            "/api/manual-albums/" + value["album_id"] + "/" + action,
            json={"expected_revision": value["revision"]} | extra,
            headers={"Idempotency-Key": action},
        )
        assert response.status_code == 409 and response.json()["error"]["code"] == "ALBUM_BUSY"
    assert album_get(client, value)["active_batch_id"] == batch["batch_id"]
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_usage")).scalar_one() == 1


def test_b23_08_cancel_does_not_release_selection_usage(container, client, source):
    pool(container, client, source)
    value = album(client)
    selection = select(container, client)
    batch = accept(client, value, selection)
    batch_control(client, batch, "cancel")
    response = accept(client, value, selection, status=409)
    assert response["error"]["code"] == "SELECTION_ALREADY_ACCEPTED"
    assert album_get(client, value)["active_batch_id"] is None


def test_b23_09_hidden_missing_remove_and_10_remove_purpose_cannot_add(container, client, source):
    value, ids = filled(container, client, source)
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:i"), {"i": ids[0]})
        tx.connection.execute(
            text("UPDATE asset_files SET status='MISSING',revision=revision+1 WHERE asset_id=:i"),
            {"i": ids[1]},
        )
        container.store.bump(tx)
    page = members(client, value)
    assert len(page["items"]) == 2 and all("thumbnail_url" not in i for i in page["items"])
    assert members(client, value, "VISIBLE")["items"] == []
    selection = member_select(container, client, value)
    invalid = accept(client, value, selection, "ADD", status=422)
    assert invalid["error"]["code"] == "SELECTION_PURPOSE_MISMATCH"
    batch = accept(client, value, selection, "REMOVE")
    run_worker(container, once=True)
    assert batch_get(client, batch)["counts"]["success"] == 2
    assert album_get(client, value)["member_count"] == 0


def test_b23_11_move_keeps_hidden_order_12_invalid_atomic_13_archive_restore(container, client, source):
    value, ids = filled(container, client, source, 3)
    initial = [i["asset_id"] for i in members(client, value)["items"]]
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:i"), {"i": initial[1]}
        )
        container.store.bump(tx)
    result = album_control(client, value, "move-member", asset_id=initial[2], before_asset_id=initial[0])
    assert [i["asset_id"] for i in members(client, value)["items"]] == [initial[2], initial[0], initial[1]]
    response = client.post(
        "/api/manual-albums/" + value["album_id"] + "/move-member",
        json={"expected_revision": result["revision"], "asset_id": initial[0], "before_asset_id": "missing"},
        headers={"Idempotency-Key": "invalid"},
    )
    assert response.status_code == 404 and album_get(client, value)["revision"] == result["revision"]
    archived = album_control(client, value, "archive")
    assert (
        archived["counts_status"] == "DISABLED"
        and archived["visible_count"] is None
        and archived["member_count"] == 3
    )
    response = client.post(
        "/api/manual-albums/" + value["album_id"] + "/rename",
        json={"expected_revision": archived["revision"], "name": "forbidden"},
        headers={"Idempotency-Key": "archived-rename"},
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "ALBUM_ARCHIVED"
    restored = album_control(client, value, "restore")
    assert restored["state"] == "ACTIVE" and restored["visible_count"] == 2 and restored["member_count"] == 3


def test_b23_15_idempotent_replay_precedes_cas(container, client):
    value = album(client, "  相册  ")
    assert value["name"] == "相册"
    route = "/api/manual-albums/" + value["album_id"] + "/rename"
    body = {"expected_revision": value["revision"], "name": "new"}
    first = post(client, route, body, key="rename-once")
    assert post(client, route, body, key="rename-once") == first
    assert (
        post(client, route, body | {"name": "different"}, key="rename-once", status=409)["error"]["code"]
        == "IDEMPOTENCY_CONFLICT"
    )


def test_b23_16_hidden_after_freeze_skips_add(container, client, source):
    ids = pool(container, client, source)
    value = album(client)
    selection = select(container, client)
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:i"), {"i": ids[0]})
        container.store.bump(tx)
    batch = accept(client, value, selection)
    run_worker(container, once=True)
    result = batch_get(client, batch)
    assert result["state"] == "PARTIAL" and result["counts"]["success"] == result["counts"]["skipped"] == 1
    assert album_get(client, value)["member_count"] == 1


@pytest.fixture(autouse=True)
def enable_manual_module(container):
    container.settings.modules.collections = True
