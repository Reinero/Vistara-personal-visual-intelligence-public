"""Independent B3a media qualification and filesystem-race probes."""

import time

import pytest
from test_browse_navigation import media, nav
from test_local_browse import browse, setup


def prepared(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    return aid, nav(client, aid), client.app.state.browse_navigation


def test_preview_cache_disappears_between_stat_and_read(container, client, source, monkeypatch):
    aid, value, workflow = prepared(container, client, source)

    def gone(_):
        raise FileNotFoundError("simulated cache removed after is_file")

    monkeypatch.setattr(container.assets.files, "thumbnail", gone)
    result = media(client, value["current"])
    assert result.status_code == 404
    assert result.json()["error"]["code"] == "THUMBNAIL_NOT_READY"
    assert nav(client, aid)["current"]["preview"]["available"] is False
    assert media(client, value["current"], "original").status_code == 200


def test_media_token_purpose_expiry_store_and_no_writes(container, client, source):
    aid, value, workflow = prepared(container, client, source)
    with container.store.read() as tx:
        before = container.store.revision(tx)
    token = workflow.tokens.open(value["current"]["media_ticket"], "media")
    wrong = dict(value["current"], media_ticket=value["context"])
    assert media(client, wrong).status_code == 403
    expired = token | {"expires_at": time.time() - 1}
    assert media(client, dict(wrong, media_ticket=workflow.tokens.seal("media", expired))).status_code == 409
    foreign = token | {"stamp": token["stamp"] | {"store_id": "foreign"}}
    # Authentic but wrong-store envelope models a defensive boundary, not a client forgery.
    assert media(client, dict(wrong, media_ticket=workflow.tokens.seal("media", foreign))).status_code == 403
    with container.store.read() as tx:
        assert container.store.revision(tx) == before


def test_media_slots_release_on_failure_and_reject_busy(container, client, source):
    _, value, workflow = prepared(container, client, source)
    assert workflow.slots.acquire(False)
    assert workflow.slots.acquire(False)
    try:
        result = media(client, value["current"])
        assert result.status_code == 429
        assert result.json()["error"]["code"] == "MEDIA_BUSY"
    finally:
        workflow.slots.release()
        workflow.slots.release()
    (source / "blue.png").write_bytes(b"changed")
    for _ in range(3):
        assert media(client, value["current"]).status_code == 409
    assert workflow.slots.acquire(False)
    assert workflow.slots.acquire(False)
    workflow.slots.release()
    workflow.slots.release()


def test_revision_changes_during_media_io_reject_response(container, client, source, monkeypatch):
    aid, value, _ = prepared(container, client, source)
    read = container.assets.navigation_content

    def changed(binding):
        raw = read(binding)
        with container.store.write() as tx:
            container.assets.organize(tx, aid, expected=0, favorite=True, note="")
        return raw

    monkeypatch.setattr(container.assets, "navigation_content", changed)
    assert media(client, value["current"], "original").status_code == 409


def test_original_budget_rejected_before_source_io(container, client, source, monkeypatch):
    _, value, workflow = prepared(container, client, source)
    token = workflow.tokens.open(value["current"]["media_ticket"], "media")
    token["file"]["width"] = 100000
    token["file"]["height"] = 100000
    item = dict(value["current"], media_ticket=workflow.tokens.seal("media", token))

    def forbidden(_):
        pytest.fail("over-budget original must be rejected before source IO")

    monkeypatch.setattr(container.assets, "navigation_content", forbidden)
    result = media(client, item, "original")
    assert result.status_code == 409
    assert result.json()["error"]["code"] == "MEDIA_RESOURCE_LIMIT"


def test_preview_budget_uses_actual_preview_pixels(container, client, source, monkeypatch):
    import io

    from PIL import Image

    import pvi_core.workflows.navigation as navigation_module

    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    encoded = io.BytesIO()
    Image.new("RGB", (2, 3), "blue").save(encoded, format="PNG")
    monkeypatch.setattr(container.assets, "thumbnail", lambda _: encoded.getvalue())
    monkeypatch.setattr(navigation_module, "MEDIA_BUDGET", 1000)
    value = nav(client, aid)
    assert value["current"]["width"] * value["current"]["height"] * 4 > 1000
    assert value["current"]["preview"]["width"] == 2
    assert value["current"]["preview"]["height"] == 3
    assert media(client, value["current"]).status_code == 200
    assert media(client, value["current"], "original").json()["error"]["code"] == "MEDIA_RESOURCE_LIMIT"


def test_supported_original_limit_uses_preview_above_32_mib(container, client, source):
    from PIL import Image
    container.assets.files.limits.max_bytes = 1024 * 1024
    Image.new("RGB", (4096, 2048), "blue").save(source / "allowed.png")
    Image.new("RGB", (4097, 2048), "green").save(source / "preview-only.png")
    setup(container, client, source)
    by_name = {a["display_name"]: a for a in browse(client)["items"]}
    allowed = nav(client, by_name["allowed.png"]["asset_id"])
    assert media(client, allowed["current"], "original").status_code == 200
    limited = nav(client, by_name["preview-only.png"]["asset_id"])
    result = media(client, limited["current"], "original")
    assert result.status_code == 409 and result.json()["error"]["code"] == "MEDIA_RESOURCE_LIMIT"
    assert media(client, limited["current"], "preview").status_code == 200


def test_detail_ticket_survives_unrelated_catalog_changes_but_rejects_hidden_asset(container, client, source):
    aid, existing, _ = prepared(container, client, source)
    request = {
        "version": 1, "action": "OPEN", "current_asset_id": aid,
        "origin": {"kind": "CATALOG", "filters": {}},
    }
    response = client.post("/api/browse/navigation/detail", json=request)
    assert response.status_code == 200
    detail = response.json()["current"]

    with container.store.write() as tx:
        container.store.bump(tx, catalog_append=True)

    assert media(client, detail, "detail").status_code == 200
    assert media(client, detail, "original").status_code == 403
    assert media(client, existing["current"], "original").status_code == 409
    assert client.post("/api/browse/navigation/adjacent", json=request).status_code == 200

    with container.store.write() as tx:
        container.store.bump(tx)

    assert media(client, detail, "detail").status_code == 200

    with container.store.write() as tx:
        tx.connection.exec_driver_sql("UPDATE asset_visibility SET hidden=1 WHERE asset_id=?", (aid,))

    assert media(client, detail, "detail").status_code == 409
