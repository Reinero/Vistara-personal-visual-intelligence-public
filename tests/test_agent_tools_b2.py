import asyncio
import base64
import io
import json
import urllib.error
from email.message import Message

import pytest
from PIL import Image
from test_agent_transports import connected
from test_auto_tags import tagged  # noqa: F401
from typer.testing import CliRunner

from pvi_core.kernel.types import PVIError
from services.agent import cli
from services.agent.tools import TOOLS, AgentTools, describe_tools
from services.worker.main import run_worker


@pytest.fixture
def tools(container, client, monkeypatch):
    return AgentTools(connected(container, client, monkeypatch))


def imported(tools, container, tmp_path, count=3, run_import=True):
    source = tmp_path / "photos"
    source.mkdir()
    for n in range(count):
        Image.new("RGB", (30 + n, 20), (n * 40, 20, 80)).save(source / f"{n}.png")
    lib = tools.call(
        "pvi_register_library", {"root": str(source), "display_name": "B2", "operation_key": "lib"}
    )
    prep = tools.call(
        "pvi_prepare_import",
        {
            "library_id": lib["library_id"],
            "expected_library_revision": lib["revision"],
            "selection": {"include": [{"relative_path": "", "kind": "DIRECTORY"}]},
            "operation_key": "prepare",
        },
    )
    run_worker(container, once=True)
    ready = tools.call("pvi_preparation", {"preparation_id": prep["preparation_id"]})
    args = {
        "preparation_id": ready["preparation_id"],
        "expected_revision": ready["revision"],
        "manifest_hash": ready["manifest_hash"],
        "operation_key": "accept",
    }
    batch = tools.call("pvi_accept_import", args)
    if run_import:
        run_worker(container, once=True)
    return lib, prep, batch, args


def test_typed_import_pagination_thumbnail_and_receipt(tools, container, tmp_path, monkeypatch):
    lib, prep, batch, accept = imported(tools, container, tmp_path)
    assert tools.call("pvi_accept_import", accept) == batch
    assert tools.call("pvi_libraries", {})["items"][0]["library_id"] == lib["library_id"]
    assert tools.call("pvi_batch", {"batch_id": batch["batch_id"]})["ingest_state"] == "SUCCEEDED"
    for name, request in [
        ("pvi_search", {"filters": {"library_ids": [lib["library_id"]]}}),
        ("pvi_preparation_items", {"preparation_id": prep["preparation_id"]}),
        ("pvi_batch_items", {"batch_id": batch["batch_id"], "view": "files"}),
    ]:
        first = tools.call(name, request | {"limit": 2})
        second = tools.call(name, request | {"limit": 2, "cursor": first["next_cursor"]})
        assert len(first["items"]) == 2 and len(second["items"]) == 1
        assert second["next_cursor"] is None
        assert not set(map(json.dumps, first["items"])) & set(map(json.dumps, second["items"]))
    asset = tools.call("pvi_search", {"filters": {}})["items"][0]["asset_id"]
    monkeypatch.setattr(container.assets, "original", lambda *a: pytest.fail("must not read originals"))
    image = tools.call("pvi_thumbnail", {"asset_id": asset})
    assert image["byte_length"] == len(base64.b64decode(image["data_base64"]))
    assert image["mime_type"] == "image/png"
    assert tools.call("pvi_asset", {"asset_id": asset})["asset_id"] == asset
    resolved = tools.call(
        "pvi_resolve_operation", {"operation": "accept_import", "path": {}, "operation_key": "accept"}
    )
    assert resolved["state"] == "FOUND" and resolved["result"] == batch


def test_search_stale_cursor_is_preserved_not_restarted(tools, container, tmp_path):
    lib, *_ = imported(tools, container, tmp_path)
    request = {"filters": {"library_ids": [lib["library_id"]]}, "limit": 1}
    first = tools.call("pvi_search", request)
    with pytest.raises(PVIError) as caught:
        tools.call(
            "pvi_search", request | {"filters": {"path_text": "changed"}, "cursor": first["next_cursor"]}
        )
    assert caught.value.code == "CURSOR_STALE"


def test_preparation_revision_cancel_and_generic_retry_owner(tools, container, source):
    lib = tools.call(
        "pvi_register_library", {"root": str(source), "display_name": "B2", "operation_key": "lib"}
    )
    prep = tools.call(
        "pvi_prepare_import",
        {
            "library_id": lib["library_id"],
            "expected_library_revision": lib["revision"],
            "selection": {"include": [{"relative_path": "", "kind": "DIRECTORY"}]},
            "operation_key": "prep",
        },
    )
    with pytest.raises(PVIError) as caught:
        tools.call(
            "pvi_cancel_preparation",
            {"preparation_id": prep["preparation_id"], "expected_revision": 999, "operation_key": "bad"},
        )
    assert caught.value.code == "REVISION_CONFLICT"
    cancelled = tools.call(
        "pvi_cancel_preparation",
        {
            "preparation_id": prep["preparation_id"],
            "expected_revision": prep["revision"],
            "operation_key": "cancel",
        },
    )
    assert cancelled["state"] == "CANCELLED"
    with pytest.raises(PVIError) as caught:
        tools.call("pvi_retry_job", {"job_id": prep["job_id"], "operation_key": "retry"})
    assert caught.value.code == "NEW_PREPARATION_REQUIRED"


def test_batch_cancel_retry_keeps_owner_revision_and_key(tools, container, tmp_path):
    lib, _, batch, _ = imported(tools, container, tmp_path, run_import=False)
    identity = {"batch_id": batch["batch_id"]}
    current = tools.call("pvi_batch", identity)
    with pytest.raises(PVIError) as caught:
        tools.call("pvi_cancel_batch", identity | {"expected_revision": 999, "operation_key": "cancel"})
    assert caught.value.code == "REVISION_CONFLICT"
    with pytest.raises(PVIError) as caught:
        tools.call("pvi_retry_job", {"job_id": current["job_id"], "operation_key": "wrong-owner"})
    assert caught.value.code == "BATCH_RETRY_REQUIRED"
    cancelled = tools.call(
        "pvi_cancel_batch",
        identity | {"expected_revision": current["revision"], "operation_key": "cancel-real"},
    )
    assert cancelled["ingest_state"] == "CANCELLED"
    # A file added after preview cannot slip into this retry.
    Image.new("RGB", (11, 11)).save(tmp_path / "photos" / "later.png")
    request = identity | {"expected_revision": cancelled["revision"], "operation_key": "retry-real"}
    retried = tools.call("pvi_retry_batch", request)
    assert retried["job_id"] != current["job_id"]
    assert tools.call("pvi_retry_batch", request) == retried
    run_worker(container, once=True)
    final = tools.call("pvi_batch", identity)
    assert final["ingest_state"] == "SUCCEEDED"
    assert tools.call("pvi_search", {"filters": {"library_ids": [lib["library_id"]]}})["total_count"] == 3


def test_generic_job_cancel_retry_and_item_paging(tools, container, source):
    lib = tools.call(
        "pvi_register_library", {"root": str(source), "display_name": "B2", "operation_key": "lib"}
    )
    with container.store.write() as tx:
        queued = container.workflows.queue(tx, lib["library_id"], False)
    job_id = queued["job_id"]
    cancelled = tools.call("pvi_cancel_job", {"job_id": job_id, "operation_key": "cancel-job"})
    assert cancelled["state"] == "CANCELLED"
    retry_request = {"job_id": job_id, "operation_key": "retry-job"}
    retried = tools.call("pvi_retry_job", retry_request)
    assert retried["job_id"] != job_id and retried["retry_of"] == job_id
    assert tools.call("pvi_retry_job", retry_request) == retried
    run_worker(container, once=True)
    assert tools.call("pvi_job", {"job_id": retried["job_id"]})["state"] == "SUCCEEDED"
    page = tools.call("pvi_job_items", {"job_id": retried["job_id"], "state": ["SUCCEEDED"], "limit": 1})
    assert len(page["items"]) == 1
    first = tools.call("pvi_jobs", {"limit": 1})
    second = tools.call("pvi_jobs", {"limit": 1, "cursor": first["next_cursor"]})
    assert first["items"][0]["job_id"] != second["items"][0]["job_id"]


def test_lost_response_resolve_then_identical_replay(tools, container, source):
    gateway = tools.client
    original = gateway.opener

    class LostAfterCommit:
        def open(self, request, timeout):
            result = original.open(request, timeout)
            result.close()
            raise urllib.error.URLError("lost after commit")

    gateway.opener = LostAfterCommit()
    request = {"root": str(source), "display_name": "B2", "operation_key": "intent"}
    with pytest.raises(PVIError) as caught:
        tools.call("pvi_register_library", request)
    assert caught.value.code == "RESULT_UNKNOWN" and caught.value.details["operation_key"] == "intent"
    gateway.opener = original
    receipt = tools.call(
        "pvi_resolve_operation", {"operation": "register_library", "operation_key": "intent"}
    )
    assert receipt["state"] == "FOUND"
    assert tools.call("pvi_register_library", request) == receipt["result"]
    with pytest.raises(PVIError) as caught:
        tools.call("pvi_register_library", request | {"display_name": "changed"})
    assert caught.value.code == "IDEMPOTENCY_CONFLICT"


@pytest.mark.parametrize("name", list(TOOLS))
def test_all_typed_tools_reject_unknown_fields_before_network(name):
    class Never:
        def call(self, *a, **kw):
            pytest.fail("invalid request reached transport")

    with pytest.raises(PVIError) as caught:
        AgentTools(Never()).call(name, {"unexpected_secret": "do-not-echo"})
    assert caught.value.code == "AGENT_TOOL_INVALID"
    assert "do-not-echo" not in str(caught.value)


@pytest.mark.parametrize(
    "payload", [{"limit": 0}, {"limit": 201}, {"limit": True}, {"limit": "2"}, {"cursor": "x" * 4097}]
)
def test_page_bounds_before_network(tools, payload):
    with pytest.raises(PVIError) as caught:
        tools.call("pvi_jobs", payload)
    assert caught.value.code == "AGENT_TOOL_INVALID"


@pytest.mark.parametrize(
    "payload",
    [
        {"operation": "search", "operation_key": "k"},
        {"operation": "cancel_job", "operation_key": "k", "path": {"job_id": "../../private"}},
        {"operation": "sealed_execute", "operation_key": "k"},
    ],
)
def test_resolve_only_allowed_write_paths(tools, payload):
    with pytest.raises(PVIError) as caught:
        tools.call("pvi_resolve_operation", payload)
    assert caught.value.code in {"AGENT_TOOL_INVALID", "AGENT_OPERATION_INVALID"}


@pytest.mark.parametrize(
    "mime,raw,expected",
    [
        ("image/png", b"\x89PNG\r\n\x1a\n" + b"x" * 1024**2, "AGENT_RESPONSE_TOO_LARGE"),
        ("text/html", b"<html>secret</html>", "AGENT_MEDIA_INVALID"),
        ("image/png", b"invalid", "AGENT_MEDIA_INVALID"),
    ],
    ids=["oversize", "wrong-mime", "wrong-signature"],
)
def test_media_rejects_oversize_and_wrong_type(tools, mime, raw, expected):
    class Reply:
        def open(self, req, timeout):
            response = io.BytesIO(raw)
            response.headers = Message()
            response.headers["Content-Type"] = mime
            return response

    tools.client.opener = Reply()
    with pytest.raises(PVIError) as caught:
        tools.call("pvi_thumbnail", {"asset_id": "a"})
    assert caught.value.code == expected


def test_cli_schema_discovery_and_typed_call(tools, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "client", lambda config: tools.client)
    listing = CliRunner().invoke(cli.app, ["tools"])
    schema = json.loads(listing.stdout)
    assert schema == describe_tools() and schema["contract_version"] == 1
    payload = tmp_path / "input.json"
    payload.write_text('{"filters":{},"limit":1}')
    result = CliRunner().invoke(cli.app, ["tool", "pvi_search", "--input", str(payload)])
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["result"]["label_scope"] == "CONFIRMED"


def test_mcp_typed_schema_search_equivalence_and_native_image(tools, container, tmp_path):
    pytest.importorskip("mcp")
    from services.agent.mcp_server import create_server

    imported(tools, container, tmp_path)
    aid = tools.call("pvi_search", {"filters": {}})["items"][0]["asset_id"]

    async def check():
        server = create_server(tools.client)
        listed = {t.name: t for t in await server.list_tools()}
        assert "request" in listed["pvi_prepare_import"].inputSchema["properties"]
        assert "BrowseFilters" in listed["pvi_search"].inputSchema["$defs"]
        for request in [{"filters": {}}, {"filters": {}, "label_scope": "EFFECTIVE"}]:
            result = await server.call_tool("pvi_search", request)
            content = result[0] if isinstance(result, tuple) else result
            payload = json.loads(next(v.text for v in content if v.type == "text"))
            assert payload["result"] == tools.call("pvi_search", request)
        result = await server.call_tool("pvi_thumbnail", {"request": {"asset_id": aid}})
        content = (
            result.content
            if hasattr(result, "content")
            else result[0]
            if isinstance(result, tuple)
            else result
        )
        assert any(v.type == "image" and v.mimeType == "image/png" for v in content)
        text = next(v.text for v in content if v.type == "text")
        assert "data_base64" not in text and "test-session" not in text

    asyncio.run(check())


def test_typed_prediction_preview_compute_and_status(tagged, monkeypatch):  # noqa: F811
    c, api, profile, aid, *_ = tagged
    tools = AgentTools(connected(c, api, monkeypatch))
    preview = tools.call("pvi_preview_prediction", {"profile_id": profile["profile_id"], "asset_ids": [aid]})
    request = {
        "profile_id": profile["profile_id"],
        "selection_id": preview["selection_id"],
        "expected_catalog_revision": preview["catalog_revision"],
        "operation_key": "predict-typed",
    }
    queued = tools.call("pvi_predict", request)
    assert tools.call("pvi_predict", request) == queued
    run_worker(c, once=True)
    run = tools.call("pvi_prediction", {"run_id": queued["run_id"]})
    assert run["state"] == "SUCCEEDED"
    assert tools.call("pvi_job", {"job_id": queued["job_id"]})["state"] == "SUCCEEDED"


def test_bounded_executable_example_retains_cursor_and_propagates_staleness(tools, container, tmp_path):
    from examples.agent_search import search_pages

    imported(tools, container, tmp_path)
    query = {"filters": {}, "limit": 1}
    first = list(search_pages(tools.client, query, max_pages=1))
    assert len(first) == 1 and first[0]["next_cursor"] is not None
    assert query == {"filters": {}, "limit": 1}  # caller state was not changed
    remaining = list(search_pages(tools.client, query | {"cursor": first[0]["next_cursor"]}, max_pages=3))
    assert len(remaining) == 2 and remaining[-1]["next_cursor"] is None
    with pytest.raises(PVIError) as caught:
        list(
            search_pages(
                tools.client, {"filters": {"path_text": "changed"}, "cursor": first[0]["next_cursor"]}
            )
        )
    assert caught.value.code == "CURSOR_STALE"
