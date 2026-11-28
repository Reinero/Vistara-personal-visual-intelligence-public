"""Ephemeral media v2 slimming must not change qualification or public descriptions."""

import copy
import json

import pytest
from PIL import Image
from test_browse_navigation import nav
from test_local_browse import browse, setup

from pvi_core.kernel.tag_types import canonical


def fixture_item(c, api, source):
    setup(c, api, source)
    aid = browse(api)["items"][0]["asset_id"]
    return nav(api, aid)["current"]


@pytest.mark.parametrize("version", [None, 1, 3, True, "2"])
def test_old_unknown_and_noninteger_media_versions_rejected(container, client, source, version):
    item = fixture_item(container, client, source)
    tokens = client.app.state.browse_navigation.tokens
    value = tokens.open(item["media_ticket"], "media")
    if version is None:
        value.pop("media_schema_version")
    else:
        value["media_schema_version"] = version
    ticket = tokens.seal("media", value)
    for method in (client.get, client.head):
        response = method("/api/browse/media", params={"ticket": ticket, "variant": "preview"})
        assert response.status_code == 409
    response = client.post(
        "/api/browse/renditions",
        json={"ticket": ticket, "recipe_id": "fit2560"},
        headers={"Idempotency-Key": "old-ticket"},
    )
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "MEDIA_TICKET_VERSION_UNSUPPORTED"
    )


def test_complete_rendition_metadata_digest_and_preview_hash(container, client, source, monkeypatch):
    item = fixture_item(container, client, source)
    original = container.assets.rendition_content

    def changed(*args):
        raw, meta = original(*args)
        return raw, {**meta, "recipe_key": "0" * 64}

    monkeypatch.setattr(container.assets, "rendition_content", changed)
    for method in (client.get, client.head):
        response = method("/api/browse/media", params={"ticket": item["media_ticket"], "variant": "fit1600"})
        assert response.status_code == 409
    monkeypatch.setattr(container.assets, "rendition_content", original)
    workflow = client.app.state.browse_navigation
    monkeypatch.setattr(workflow, "preview_content", lambda _: b"changed cached preview")
    for method in (client.get, client.head):
        assert (
            method(
                "/api/browse/media", params={"ticket": item["media_ticket"], "variant": "preview"}
            ).status_code
            == 409
        )


def test_missing_rendition_cannot_be_promoted_under_old_ticket(container, client, source):
    from test_layered_renditions import prepare

    from services.worker.main import run_worker

    item = fixture_item(container, client, source)
    prepare(client, item)
    run_worker(container, once=True)
    for method in (client.get, client.head):
        assert (
            method(
                "/api/browse/media", params={"ticket": item["media_ticket"], "variant": "fit2560"}
            ).status_code
            == 409
        )
    fresh = nav(client, item["asset_id"])["current"]
    assert (
        client.get(
            "/api/browse/media", params={"ticket": fresh["media_ticket"], "variant": "fit2560"}
        ).status_code
        == 200
    )


def test_public_fields_unchanged_and_representative_wire_sizes(container, client, source):
    for i in range(2):
        Image.new("RGB", (80 + i, 60), (70 + i, 20, 10)).save(source / f"extra-{i}.png")
    setup(container, client, source)
    items = browse(client, sort="name_asc")["items"]
    result = nav(client, items[1]["asset_id"], {"kind": "CATALOG", "filters": {"sort": "name_asc"}})
    tokens = client.app.state.browse_navigation.tokens
    old = copy.deepcopy(result)
    sizes = []
    for name in ("previous", "current", "next"):
        item = result[name]
        value = tokens.open(item["media_ticket"], "media")
        assert value["media_schema_version"] == 2
        assert set(value["file"]) == {
            "asset_id",
            "file_id",
            "file_revision",
            "library_id",
            "library_revision",
            "width",
            "height",
            "format",
        }
        assert all(
            k in item
            for k in (
                "preview",
                "renditions",
                "media_key",
                "qualification_key",
                "display_name",
                "anchor",
                "original_byte_size",
                "original_supported",
            )
        )
        previous = {k: v for k, v in value.items() if k not in ("media_schema_version", "renditions")}
        previous["file"] = {k: v for k, v in item.items() if k != "media_ticket"}
        old[name]["media_ticket"] = tokens.seal("media", previous)
        sizes.append(
            {
                "slot": name,
                "before_ticket_utf8": len(old[name]["media_ticket"].encode()),
                "after_ticket_utf8": len(item["media_ticket"].encode()),
            }
        )
        for method in (client.get, client.head):
            assert (
                method(
                    "/api/browse/media", params={"ticket": item["media_ticket"], "variant": "preview"}
                ).status_code
                == 200
            )
        if name != "current":
            assert (
                client.head(
                    "/api/browse/media", params={"ticket": item["media_ticket"], "variant": "original"}
                ).status_code
                == 403
            )
    measured = {
        "scope": "3 generated images, fit1600 READY and fit2560 MISSING; old v1 ticket reconstructed using unchanged public DTO and same signing envelope; no timing/RSS inference",
        "tickets": sizes,
        "before_response_utf8": len(canonical(old).encode()),
        "after_response_utf8": len(canonical(result).encode()),
    }
    assert measured["after_response_utf8"] < measured["before_response_utf8"]
    print("TICKET_SIZE_EVIDENCE=" + json.dumps(measured))
