import asyncio
import copy
import hashlib
import json
from pathlib import Path

import pytest
from test_agent_transports import connected
from test_auto_tags import tagged  # noqa: F401
from typer.testing import CliRunner

from pvi_core.platform.config import Settings
from scripts.prepare_agent_acceptance import prepare
from scripts.run_agent_host_acceptance import WRITES, start_owned, stop_owned, verify, verify_trace
from services.agent import cli
from services.agent.connection import connection
from services.desktop.runtime_controller import write_profile
from services.worker.main import run_worker


def test_connection_is_offline_absolute_and_contains_no_session(tmp_path):
    config = write_profile(Settings(data_dir=tmp_path / "absent"), tmp_path / "backend.toml")
    result = CliRunner().invoke(cli.app, ["connection", "--config", str(config)])
    assert result.exit_code == 0
    description = json.loads(result.stdout)["result"]
    assert description == connection(config)
    assert Path(description["command"]).is_absolute()
    assert description["args"][-1] == str(config)
    assert "token" not in result.stdout.lower()
    assert not (tmp_path / "absent").exists()


def test_connection_rejects_project_config_without_echo(tmp_path):
    config = tmp_path / "pyproject.toml"
    config.write_text('[project]\nname="private-secret"')
    result = CliRunner().invoke(cli.app, ["connection", "--config", str(config)])
    assert result.exit_code == 1
    assert "PROJECT_CONFIG_NOT_RUNTIME" in result.stdout and "private-secret" not in result.stdout


def test_connection_stdio_works_outside_checkout(tmp_path):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = write_profile(Settings(data_dir=tmp_path / "absent"), tmp_path / "backend.toml")
    descriptor = connection(config)

    async def check():
        params = StdioServerParameters(
            command=descriptor["command"], args=descriptor["args"], env=descriptor["env"], cwd=str(tmp_path)
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert any(t.name == "pvi_thumbnail" for t in (await session.list_tools()).tools)
                reply = await session.call_tool("pvi_readiness", {})
                report = json.loads(next(v.text for v in reply.content if v.type == "text"))
                assert report["result"]["state"] == "NOT_INITIALIZED"

    asyncio.run(check())


def test_prediction_items_and_actual_tag_names_are_available(tagged, monkeypatch):  # noqa: F811
    c, api, profile, aid, *_ = tagged
    gateway = connected(c, api, monkeypatch)
    preview = gateway.call(
        "preview_prediction", body={"profile_id": profile["profile_id"], "asset_ids": [aid]}
    )
    run = gateway.call(
        "predict",
        body={
            "profile_id": profile["profile_id"],
            "selection_id": preview["selection_id"],
            "expected_catalog_revision": preview["catalog_revision"],
        },
        operation_key="b3-predict",
    )
    run_worker(c, once=True)
    items = gateway.call("prediction_items", path={"run_id": run["run_id"]}, query={"limit": 1})
    assert items["items"][0]["asset_id"] == aid and items["items"][0]["state"] == "SUCCEEDED"
    tags = gateway.call(
        "asset_tags", path={"asset_id": aid}, query={"profile_id": profile["profile_id"], "limit": 20}
    )
    assert "test_shape" in json.dumps(tags)


def test_preparation_never_reuses_existing_directory(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    target = tmp_path / "existing"
    target.mkdir()
    original = target / "keep.txt"
    original.write_text("original")
    with pytest.raises(FileExistsError):
        prepare(target, manifest)
    assert original.read_text() == "original" and list(target.iterdir()) == [original]


def trace_fixture():
    keys = {op: "key-" + op for op in WRITES}
    claim = {"query": "raw_tag:sun", "library_id": "lib", "found_asset_ids": ["a"]}
    events = []

    def add(tool, arguments, payload, image=False):
        content = [{"type": "text", "text": json.dumps(payload)}]
        if image:
            content.append({"type": "image", "data": "fixture", "mimeType": "image/png"})
        events.append(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "server": "pvi",
                    "tool": tool,
                    "arguments": arguments,
                    "status": "completed",
                    "result": {"content": content},
                },
            }
        )

    add("pvi_operations", {}, {})
    for op in WRITES:
        add("pvi_call", {"operation": op, "operation_key": keys[op]}, {"ok": True, "result": {}})
    add(
        "pvi_search",
        {"filters": {"library_ids": ["lib"]}, "label_scope": "EFFECTIVE", "filter_query": claim["query"]},
        {"ok": True, "result": {"items": [{"asset_id": "a"}]}},
    )
    add("pvi_thumbnail", {"request": {"asset_id": "a"}}, {"ok": True, "result": {}}, image=True)
    return events, keys, claim


@pytest.mark.parametrize(
    "corrupt", [None, "scope", "query", "thumbnail", "key", "shell", "business-error", "missing-write"]
)
def test_trace_requires_actual_complete_host_workflow(tmp_path, corrupt):
    events, keys, claim = trace_fixture()
    if corrupt == "scope":
        events[-2]["item"]["arguments"]["label_scope"] = "CONFIRMED"
    if corrupt == "query":
        events[-2]["item"]["arguments"]["filter_query"] = ""
    if corrupt == "thumbnail":
        events[-1]["item"]["arguments"]["request"]["asset_id"] = "other"
    if corrupt == "key":
        events[1]["item"]["arguments"]["operation_key"] = "replacement"
    if corrupt == "shell":
        events.append({"type": "item.completed", "item": {"type": "command_execution"}})
    if corrupt == "business-error":
        events[1]["item"]["result"]["content"][0]["text"] = '{"ok":false}'
    if corrupt == "missing-write":
        del events[1]
    path = tmp_path / "trace.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in events))
    if corrupt:
        with pytest.raises(ValueError):
            verify_trace(path, keys, claim)
    else:
        assert verify_trace(path, keys, claim)["native_images"] == 1


def test_existing_backend_is_never_stopped():
    class Existing:
        child = None

        def probe(self, settings):
            return {"running": True}

        def start(self, *a, **k):
            pytest.fail("must not start")

        def stop(self, *a, **k):
            pytest.fail("must not stop an unowned backend")

    controller = Existing()
    with pytest.raises(ValueError):
        start_owned(controller, None, "unused")
    assert stop_owned(controller, None)["state"] == "NOT_STARTED"


@pytest.mark.parametrize(
    "corrupt", [None, "asset-id", "sample-hash", "prediction-items", "model", "query-result"]
)
def test_api_verification_binds_assets_model_and_publication(tmp_path, corrupt):
    (tmp_path / "one.png").write_bytes(b"original")
    sha = hashlib.sha256(b"original").hexdigest()
    env = {
        "source": str(tmp_path),
        "sample_count": 1,
        "samples": [{"name": "one.png", "sha256": sha}],
        "model": {"fingerprint": "model"},
    }
    claim = {
        "asset_ids": ["a"],
        "found_asset_ids": ["a"],
        "library_id": "lib",
        "preparation_id": "prep",
        "batch_id": "batch",
        "run_id": "run",
        "profile_id": "profile",
        "prediction_job_id": "pj",
        "publication_job_id": "sj",
        "source_set_id": "ss",
        "query": "raw_tag:sun",
    }
    responses = {
        "batch": {
            "ingest_state": "SUCCEEDED",
            "library_id": "lib",
            "preparation_id": "prep",
            "counts": {"succeeded": 1},
        },
        "batch_items": {"items": [{"asset_id": "a", "sha256": sha}], "next_cursor": None},
        "prediction": {"state": "SUCCEEDED", "profile_id": "profile", "job_id": "pj", "asset_count": 1},
        "prediction_items": {"items": [{"asset_id": "a", "state": "SUCCEEDED"}], "next_cursor": None},
        "job": {"state": "SUCCEEDED"},
        "projection_readiness": {"current": True},
        "source_context": {
            "source_set_id": "ss",
            "members": [{"profile_id": "profile", "fingerprint": "model"}],
        },
        "search": {"items": [{"asset_id": "a"}]},
    }
    if corrupt == "asset-id":
        claim["asset_ids"] = ["invented"]
    if corrupt == "sample-hash":
        responses["batch_items"]["items"][0]["sha256"] = "other"
    if corrupt == "prediction-items":
        responses["prediction_items"]["items"] = []
    if corrupt == "model":
        responses["source_context"]["members"][0]["fingerprint"] = "other"
    if corrupt == "query-result":
        claim["found_asset_ids"] = ["other"]

    class ReadAPI:
        def call(self, operation, **kwargs):
            return copy.deepcopy(responses[operation])

    if corrupt:
        with pytest.raises(ValueError):
            verify(ReadAPI(), claim, env)
    else:
        assert verify(ReadAPI(), claim, env)["originals_unchanged"]
