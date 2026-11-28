"""Two external Codex hosts exercise shared write keys against a fresh local backend."""

import argparse
import hashlib
import json
import os
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil

from pvi_core.platform.config import Settings
from scripts.run_agent_host_acceptance import start_owned, stop_owned
from services.agent.client import AgentClient
from services.agent.connection import connection
from services.desktop.runtime_controller import RuntimeController, initialize, write_profile


def run(destination, host, approved=False):
    if not approved:
        raise ValueError("--approve-fixture-tools is required")
    host = Path(host).resolve(strict=True)
    host_version = subprocess.check_output([str(host), "--version"], text=True, timeout=10).strip()
    destination = Path(destination).absolute()
    destination.mkdir(parents=True, exist_ok=False)
    roots = {name: destination / name for name in ("shared", "agent-a", "agent-b")}
    for root in roots.values():
        root.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(data_dir=destination / "data", api={"port": port})
    initialize(settings)
    config = write_profile(settings, destination / "backend.toml")
    keys = {"shared": "b3c-shared", "conflict": "b3c-conflict"}
    (destination / "intent-keys.json").write_text(json.dumps(keys), encoding="utf-8")
    descriptor = connection(config)
    names = ["pvi_register_library", "pvi_resolve_operation", "pvi_libraries"]

    def launch(name):
        command = [
            str(host),
            "exec",
            "--ignore-user-config",
            "--ephemeral",
            "--skip-git-repo-check",
            "-C",
            str(destination),
            "-s",
            "read-only",
            "-c",
            'approval_policy="never"',
            "--json",
        ]
        for key in ("command", "args", "cwd", "startup_timeout_sec", "tool_timeout_sec"):
            command += ["-c", f"mcp_servers.pvi.{key}={json.dumps(descriptor[key])}"]
        command += [
            "-c",
            "mcp_servers.pvi.env.PYTHONPATH=" + json.dumps(descriptor["env"]["PYTHONPATH"]),
            "-c",
            "mcp_servers.pvi.enabled_tools=" + json.dumps(names),
        ]
        for tool in names:
            command += ["-c", f'mcp_servers.pvi.tools.{tool}.approval_mode="approve"']
        command.append("-")
        prompt = f"""You are {name}, an external PVI concurrency acceptance agent.
Use only the supplied PVI MCP tools, no shell or direct HTTP. You are authorized to register these empty fixture directories.
Keys are already durably saved by the caller. First call pvi_register_library(request={{"root":{json.dumps(str(roots["shared"]))},"display_name":"shared","operation_key":"b3c-shared"}}).
Then call pvi_register_library(request={{"root":{json.dumps(str(roots[name]))},"display_name":"race","operation_key":"b3c-conflict"}}).
Another agent submits the identical first request and a different second root using the same second key.
For the second request IDEMPOTENCY_CONFLICT is an expected outcome. Never change any operation key or payload.
Resolve BOTH original keys with pvi_resolve_operation(request={{"operation":"register_library","path":{{}},"operation_key":<original key>}}).
Report the actual outcomes. Do not mistake business ok:false for success. No other writes are authorized.
"""
        (destination / f"{name}-prompt.txt").write_text(prompt, encoding="utf-8")
        with (
            (destination / f"{name}.jsonl").open("w", encoding="utf-8") as out,
            (destination / f"{name}.stderr").open("w", encoding="utf-8") as err,
        ):
            child = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            try:
                child.communicate(prompt.encode(), timeout=240)
            except subprocess.TimeoutExpired:
                for descendant in psutil.Process(child.pid).children(recursive=True):
                    descendant.terminate()
                child.kill()
                child.wait()
                raise
        if child.returncode:
            raise RuntimeError(name + " failed")

    controller = RuntimeController()
    report = {
        "state": "FAILED",
        "host_version": host_version,
    }
    try:
        start_owned(controller, settings, config)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(launch, ["agent-a", "agent-b"]))
        writes = []
        for name in ("agent-a", "agent-b"):
            observed = []
            for line in (destination / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
                event = json.loads(line)
                item = event.get("item", {})
                if item.get("type") == "command_execution":
                    raise ValueError("host bypassed MCP")
                if event.get("type") == "item.completed" and item.get("type") == "mcp_tool_call":
                    if item.get("server") != "pvi" or item.get("tool") not in names:
                        raise ValueError("host called an unapproved tool")
                    if (
                        item.get("status") != "completed"
                        or item.get("error")
                        or (item.get("result") or {}).get("isError")
                    ):
                        raise ValueError("host tool transport failed")
                    if item["tool"] == "pvi_register_library":
                        request = item["arguments"]["request"]
                        expected_root = (
                            roots["shared"] if request["operation_key"] == keys["shared"] else roots[name]
                        )
                        expected_name = "shared" if request["operation_key"] == keys["shared"] else "race"
                        if (
                            Path(request["root"]).resolve() != expected_root
                            or request["display_name"] != expected_name
                        ):
                            raise ValueError("host changed the authorized fixture intent")
                        payload = json.loads(
                            next(v["text"] for v in item["result"]["content"] if v["type"] == "text")
                        )
                        observed.append((item["arguments"]["request"]["operation_key"], payload))
            if len(observed) != 2 or [key for key, _ in observed] != list(keys.values()):
                raise ValueError("host did not execute the two original intents")
            writes.append(observed)
        if not writes[0][0][1]["ok"] or writes[0][0] != writes[1][0]:
            raise ValueError("identical intents did not replay identically")
        race = [rows[1][1] for rows in writes]
        if (
            sum(row["ok"] for row in race) != 1
            or next(row for row in race if not row["ok"])["error"]["code"] != "IDEMPOTENCY_CONFLICT"
        ):
            raise ValueError("conflicting intents were not exclusive")
        client = AgentClient(settings)
        if len(client.call("libraries")["items"]) != 2:
            raise ValueError("unexpected durable library count")
        for key in keys.values():
            if (
                client.call(
                    "resolve", body={"method": "POST", "path": "/api/libraries", "idempotency_key": key}
                )["state"]
                != "FOUND"
            ):
                raise ValueError("original receipt missing")
        report.update(
            state="VERIFIED",
            hosts=2,
            register_calls=4,
            unique_libraries=2,
            original_receipts=2,
            identical_payload_replayed=True,
            different_payload_rejected=True,
            transcript_sha256={
                name: hashlib.sha256((destination / f"{name}.jsonl").read_bytes()).hexdigest()
                for name in ("agent-a", "agent-b")
            },
        )
    finally:
        try:
            report["stop"] = stop_owned(controller, settings)
        except Exception as exc:
            report["stop"] = {"state": "STOP_FAILED", "error_type": type(exc).__name__}
        if report["stop"]["state"] != "STOPPED":
            report["state"] = "FAILED"
        (destination / "evidence.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if report["state"] != "VERIFIED":
        raise RuntimeError("acceptance or cleanup failed")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--host", type=Path, required=True)
    parser.add_argument("--approve-fixture-tools", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.destination, args.host, args.approve_fixture_tools)))
