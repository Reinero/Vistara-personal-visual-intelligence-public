import asyncio
import io
import json
import sys
import urllib.error
from email.message import Message
from urllib.parse import urlsplit

import pytest
from PIL import Image
from test_auto_tags import tagged  # noqa: F401
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401
from typer.testing import CliRunner

from pvi_core.kernel.types import PVIError
from services.agent.client import AgentClient
from services.worker.main import run_worker


@pytest.fixture
def gateway(container, client, monkeypatch):
    return connected(container, client, monkeypatch)


def connected(container, client, monkeypatch):
    gateway = AgentClient(container.settings)
    monkeypatch.setattr(
        gateway.runtime,
        "probe",
        lambda settings: {"url": f"http://127.0.0.1:{settings.api.port}/#token=test-session", "status": {}},
    )

    class Bridge:
        def open(self, req, timeout):
            url = urlsplit(req.full_url)
            response = client.request(
                req.method,
                url.path + ("?" + url.query if url.query else ""),
                content=req.data,
                headers=dict(req.header_items()),
            )
            if response.status_code >= 400:
                raise urllib.error.HTTPError(
                    req.full_url, response.status_code, "", {}, io.BytesIO(response.content)
                )
            stream = io.BytesIO(response.content)
            stream.headers = Message()
            stream.headers["Content-Type"] = response.headers.get("content-type", "application/octet-stream")
            return stream

    gateway.opener = Bridge()
    return gateway


def test_agent_tag_existing_import_batch_with_current_dual_sources(dual, monkeypatch):  # noqa: F811
    from test_ingest_tagging import intake

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    gateway = connected(c, api, monkeypatch)
    from services.agent.tools import AgentTools

    typed = AgentTools(gateway)
    batch, _, _ = intake(dual, "IMPORT_ONLY")
    drain(c)
    current = gateway.call("batch", path={"batch_id": batch["batch_id"]})
    context = typed.call("pvi_source_context", {})
    result = typed.call("pvi_tag_batch", {
        "batch_id": batch["batch_id"], "expected_revision": current["revision"],
        "expected_source_context": context, "operation_key": "tag-existing",
    })
    assert result["batch_id"] == batch["batch_id"]
    run_worker(c, once=True)
    drain(c)
    completed = gateway.call("batch", path={"batch_id": batch["batch_id"]})
    assert completed["publication_state"] == "CURRENT"
    assert len(completed["source_progress"]) == 2


def test_agent_import_search_and_same_key_recovery(gateway, container, tmp_path):
    source = tmp_path / "photos"
    source.mkdir()
    Image.new("RGB", (20, 30), "navy").save(source / "test.png")
    with pytest.raises(PVIError) as caught:
        gateway.call("register_library", body={"root": str(source), "display_name": "Agent"})
    assert caught.value.code == "OPERATION_KEY_REQUIRED"
    lib = gateway.call(
        "register_library", body={"root": str(source), "display_name": "Agent"}, operation_key="register1"
    )
    prep = gateway.call(
        "prepare_import",
        body={
            "library_id": lib["library_id"],
            "expected_library_revision": lib["revision"],
            "selection": {
                "format_version": 1,
                "include": [{"relative_path": "", "kind": "DIRECTORY", "recursive": False}],
                "exclude": [],
                "filters": {},
            },
        },
        operation_key="prepare1",
    )
    run_worker(container, once=True)
    ready = gateway.call("preparation", path={"preparation_id": prep["preparation_id"]})
    assert ready["state"] == "READY"
    body = {
        "preparation_id": ready["preparation_id"],
        "expected_revision": ready["revision"],
        "manifest_hash": ready["manifest_hash"],
        "mode": "IMPORT_ONLY",
    }
    batch = gateway.call("accept_import", body=body, operation_key="accept1")
    assert gateway.call("accept_import", body=body, operation_key="accept1") == batch
    run_worker(container, once=True)
    assert gateway.call("batch", path={"batch_id": batch["batch_id"]})["ingest_state"] == "SUCCEEDED"
    result = gateway.call("search", body={"filters": {"path_text": "test.png"}})
    assert result["total_count"] == 1
    receipt = gateway.call(
        "resolve", body={"method": "POST", "path": "/api/ingest/batches", "idempotency_key": "accept1"}
    )
    assert receipt["state"] == "FOUND"
    assert (source / "test.png").is_file()


@pytest.mark.parametrize("path", ["../jobs", "/api/jobs", "a?token=secret", "id/../../x"])
def test_agent_rejects_path_escape_before_network(gateway, path):
    with pytest.raises(PVIError) as caught:
        gateway.call("batch", path={"batch_id": path})
    assert caught.value.code == "AGENT_PATH_INVALID"


def test_unknown_write_result_keeps_original_key(gateway):
    class Lost:
        def open(self, *a, **kw):
            raise urllib.error.URLError("synthetic lost response")

    gateway.opener = Lost()
    with pytest.raises(PVIError) as caught:
        gateway.call("register_library", body={}, operation_key="original")
    assert caught.value.code == "RESULT_UNKNOWN"
    assert caught.value.details["operation_key"] == "original"


def test_agent_does_not_assume_stale_session(gateway, monkeypatch):
    monkeypatch.setattr(gateway.runtime, "probe", lambda settings: None)
    with pytest.raises(PVIError) as caught:
        gateway.call("runtime")
    assert caught.value.code == "AGENT_BACKEND_UNAVAILABLE"


def test_cli_and_mcp_share_the_gateway(gateway, monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    from services.agent import cli
    from services.agent.mcp_server import create_server

    monkeypatch.setattr(cli, "client", lambda config: gateway)
    payload = tmp_path / "query.json"
    payload.write_text(json.dumps({"body": {"filters": {}}}))
    result = CliRunner().invoke(cli.app, ["call", "search", "--input", str(payload)])
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["result"]["total_count"] == 0

    async def check():
        server = create_server(gateway)
        tools = await server.list_tools()
        from services.agent.tools import TOOLS

        assert {v.name for v in tools} == set(TOOLS) | {"pvi_operations", "pvi_call", "pvi_readiness"}
        result = await server.call_tool("pvi_search", {"filters": {}})
        assert "total_count" in str(result)

    asyncio.run(check())


@pytest.mark.parametrize("read_only", [False, True])
def test_real_mcp_stdio_initialization_and_discovery(tmp_path, read_only):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from pvi_core.platform.config import Settings
    from services.desktop.runtime_controller import write_profile

    config = write_profile(Settings(data_dir=tmp_path / "not-running"), tmp_path / "agent.toml")

    async def check():
        args = ["-m", "services.cli.main", "agent", "mcp", "--config", str(config)]
        if read_only:
            args.append("--read-only")
        params = StdioServerParameters(command=sys.executable, args=args)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                from services.agent.tools import TOOLS

                listed = {tool.name: tool for tool in (await session.list_tools()).tools}
                assert (
                    initialized.instructions
                    and "only for an unfamiliar operation" in initialized.instructions
                )
                assert ("Preserve operation_key" in initialized.instructions) is not read_only
                assert "holding_umbrella" in listed["pvi_call"].description
                assert listed["pvi_search"].description == TOOLS["pvi_search"].description
                assert "query_unknown_count" in listed["pvi_search"].description
                assert "match_explanation" in listed["pvi_search"].description
                assert "a separate visual-inspection status" in initialized.instructions
                for part in (
                    "source_truths", "source_reasons", "filenames are identifiers", "判断未知", "未逐张目视核验", "JSON/Base64"
                ):
                    assert part in listed["pvi_search"].description
                assert ("pvi_register_library" in listed) is not read_only
                if not read_only:
                    assert len(listed) == len(TOOLS) + 3
                result = await session.call_tool("pvi_operations", {})
                assert not result.isError and ("prepare_import" in str(result)) is not read_only
                diagnosis = await session.call_tool("pvi_readiness", {})
                assert not diagnosis.isError
                payload = json.loads(next(item.text for item in diagnosis.content if item.type == "text"))
                assert payload["result"]["state"] == "NOT_INITIALIZED"
                assert not (tmp_path / "not-running").exists()
                typed = await session.call_tool("pvi_job", {"request": {"job_id": "offline-job"}})
                payload = json.loads(next(item.text for item in typed.content if item.type == "text"))
                assert payload["error"]["code"] == "AGENT_BACKEND_UNAVAILABLE"

    asyncio.run(check())
