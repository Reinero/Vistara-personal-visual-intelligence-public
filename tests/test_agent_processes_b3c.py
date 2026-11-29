import asyncio
import hashlib
import http.client
import json
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack

import psutil
import pytest
from PIL import Image
from test_agent_faults_b3c import live_backend, until  # noqa: F401

from pvi_core.kernel.types import PVIError
from services.agent.client import AgentClient
from services.agent.connection import connection


def test_lost_commit_old_session_and_long_lived_clients_recover(live_backend, source, monkeypatch):  # noqa: F811
    controller, settings, config = live_backend
    a, b = AgentClient(settings), AgentClient(settings)
    previous = controller.core_session(settings)
    session_file = settings.data_dir / "runtime/session.json"
    old_bytes = session_file.read_bytes()
    original = a.opener

    class Lost:
        def open(self, request, timeout):
            with original.open(request, timeout=timeout) as response:
                response.read()
            raise http.client.IncompleteRead(b"lost after commit", 20)

    a.opener = Lost()
    body = {"root": str(source), "display_name": "recover"}
    with pytest.raises(PVIError) as caught:
        a.call("register_library", body=body, operation_key="lost-intent")
    assert caught.value.code == "RESULT_UNKNOWN"
    a.opener = original
    controller.stop(settings)
    with pytest.raises(PVIError) as caught:
        b.call("libraries")
    assert caught.value.code == "AGENT_BACKEND_UNAVAILABLE"
    controller.start(config)
    assert controller.probe(settings)["status"]["epoch"] != previous["status"]["epoch"]
    raw = json.loads(old_bytes)
    request = urllib.request.Request(
        raw["url"] + "/api/libraries", headers={"Authorization": "Bearer " + raw["token"]}
    )
    with pytest.raises(urllib.error.HTTPError) as caught:
        original.open(request, timeout=3)
    assert caught.value.code == 401
    new_bytes = session_file.read_bytes()
    try:
        session_file.write_bytes(old_bytes)
        with pytest.raises(PVIError) as caught:
            a.call("libraries")
        assert caught.value.code == "AGENT_BACKEND_UNAVAILABLE"
    finally:
        session_file.write_bytes(new_bytes)
    with monkeypatch.context() as patch:
        patch.setattr(b.runtime, "core_session", lambda _: previous)
        with pytest.raises(PVIError) as caught:
            b.call("register_library", body=body, operation_key="stale-request")
        assert caught.value.status == 401
    receipt = a.call(
        "resolve", body={"method": "POST", "path": "/api/libraries", "idempotency_key": "lost-intent"}
    )
    assert receipt["state"] == "FOUND"
    assert a.call("register_library", body=body, operation_key="lost-intent") == receipt["result"]
    assert len(b.call("libraries")["items"]) == 1
    assert (
        b.call(
            "resolve", body={"method": "POST", "path": "/api/libraries", "idempotency_key": "stale-request"}
        )["state"]
        == "NOT_FOUND"
    )


def test_two_cli_processes_same_key_and_conflicting_payload(live_backend, source, tmp_path):  # noqa: F811
    _, settings, config = live_backend

    def invoke(number, root, key):
        request = tmp_path / f"request-{number}.json"
        request.write_text(json.dumps({"root": str(root), "display_name": "CLI", "operation_key": key}))
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "services.cli.main",
                "agent",
                "tool",
                "pvi_register_library",
                "--config",
                str(config),
                "--input",
                str(request),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return process.returncode, json.loads(process.stdout)

    with ThreadPoolExecutor(2) as pool:
        same = list(pool.map(lambda n: invoke(n, source, "shared"), [1, 2]))
        assert all(code == 0 for code, _ in same) and same[0][1] == same[1][1]
        roots = [tmp_path / "one", tmp_path / "two"]
        for root in roots:
            root.mkdir()
        race = list(pool.map(lambda n: invoke(n + 3, roots[n], "conflict"), [0, 1]))
    assert sorted(code for code, _ in race) == [0, 1]
    assert next(value for code, value in race if code)["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(AgentClient(settings).call("libraries")["items"]) == 2


def test_two_persistent_mcp_sessions_survive_backend_restart(live_backend, source):  # noqa: F811
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    controller, settings, config = live_backend
    description = connection(config)

    async def check():
        async with AsyncExitStack() as stack:
            sessions = []
            for _ in range(2):
                streams = await stack.enter_async_context(
                    stdio_client(
                        StdioServerParameters(
                            command=description["command"],
                            args=description["args"],
                            cwd=description["cwd"],
                            env=description["env"],
                        )
                    )
                )
                session = await stack.enter_async_context(ClientSession(*streams))
                await session.initialize()
                sessions.append(session)

            async def call(session, name, request):
                reply = await session.call_tool(name, {"request": request})
                return json.loads(next(v.text for v in reply.content if v.type == "text"))

            request = {"root": str(source), "display_name": "MCP", "operation_key": "mcp-shared"}
            results = await asyncio.gather(*(call(s, "pvi_register_library", request) for s in sessions))
            assert results[0]["ok"] and results[0] == results[1]
            await asyncio.to_thread(controller.stop, settings)
            offline = await call(sessions[0], "pvi_libraries", {})
            assert offline["error"]["code"] == "AGENT_BACKEND_UNAVAILABLE"
            await asyncio.to_thread(controller.start, config)
            replay = await asyncio.gather(*(call(s, "pvi_register_library", request) for s in sessions))
            assert replay == results
            listing = await call(sessions[1], "pvi_libraries", {})
            assert len(listing["result"]["items"]) == 1

    asyncio.run(check())


def actual_worker(controller):
    children = psutil.Process(controller.child.pid).children(recursive=True)
    return [child for child in children if "services.worker.entry" in child.cmdline()][-1]


def prepare_scope(client, root):
    library = client.call(
        "register_library", body={"root": str(root), "display_name": "scope"}, operation_key="scope-lib"
    )
    preparation = client.call(
        "prepare_import",
        body={
            "library_id": library["library_id"],
            "expected_library_revision": library["revision"],
            "selection": {"include": [{"relative_path": "", "kind": "DIRECTORY"}]},
        },
        operation_key="scope-prepare",
    )

    def ready():
        value = client.call("preparation", path={"preparation_id": preparation["preparation_id"]})
        return value if value["state"] == "READY" else None

    return until(ready, timeout=40)


def accept_scope(client, ready):
    return client.call(
        "accept_import",
        body={
            "preparation_id": ready["preparation_id"],
            "expected_revision": ready["revision"],
            "manifest_hash": ready["manifest_hash"],
            "mode": "IMPORT_ONLY",
        },
        operation_key="scope-accept",
    )


def test_two_agents_revision_cancel_retry_race(live_backend, source):  # noqa: F811
    controller, settings, _ = live_backend
    a, b = AgentClient(settings), AgentClient(settings)
    ready = prepare_scope(a, source)
    worker = actual_worker(controller)
    worker.suspend()
    try:
        batch = accept_scope(a, ready)
        path = {"batch_id": batch["batch_id"]}

        def race(operation, revision, prefix):
            def attempt(pair):
                n, client = pair
                try:
                    return client.call(
                        operation,
                        path=path,
                        body={"expected_revision": revision},
                        operation_key=prefix + str(n),
                    )
                except PVIError as exc:
                    return exc.code

            with ThreadPoolExecutor(2) as pool:
                return list(pool.map(attempt, enumerate([a, b])))

        cancelled = race("cancel_batch", batch["revision"], "cancel-")
        assert "REVISION_CONFLICT" in cancelled
        current = a.call("batch", path=path)
        assert current["ingest_state"] == "CANCELLED"
        retried = race("retry_batch", current["revision"], "retry-")
        assert "REVISION_CONFLICT" in retried and sum(isinstance(v, dict) for v in retried) == 1
    finally:
        worker.resume()
    until(lambda: a.call("batch", path=path)["ingest_state"] == "SUCCEEDED")


def test_worker_killed_after_checkpoint_resumes_same_frozen_job(live_backend, tmp_path, record_property):  # noqa: F811
    controller, settings, config = live_backend
    source = tmp_path / "many"
    source.mkdir()
    count = 256
    hashes = {}
    for number in range(count):
        path = source / f"{number:04}.png"
        Image.new("RGB", (512, 512), (number, 80, 110)).save(path)
        hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    client = AgentClient(settings)
    ready = prepare_scope(client, source)
    batch = accept_scope(client, ready)
    path = {"batch_id": batch["batch_id"]}

    def partial():
        value = client.call("batch", path=path)
        return (
            value if value["ingest_state"] == "RUNNING" and 0 < value["counts"]["succeeded"] < count else None
        )

    checkpoint = until(partial, timeout=40)
    worker = actual_worker(controller)
    worker.kill()
    worker.wait(timeout=10)
    until(lambda: not client.call("runtime")["worker_online"], timeout=8)
    Image.new("RGB", (12, 12)).save(source / "outside-frozen-scope.png")
    controller.stop(settings)
    controller.start(config)
    until(lambda: client.call("batch", path=path)["ingest_state"] == "SUCCEEDED", timeout=60)
    final = client.call("batch", path=path)
    assert final["job_id"] == checkpoint["job_id"] and final["counts"]["succeeded"] == count
    job = client.call("job", path={"job_id": final["job_id"]})
    assert job["attempts"] == 2
    assert client.call("search", body={"filters": {}})["total_count"] == count
    assert all(
        hashlib.sha256((source / name).read_bytes()).hexdigest() == sha for name, sha in hashes.items()
    )
    record_property("recovered_frozen_files", count)
    record_property("completed_before_kill", checkpoint["counts"]["succeeded"])
    record_property("same_job_attempts", job["attempts"])
