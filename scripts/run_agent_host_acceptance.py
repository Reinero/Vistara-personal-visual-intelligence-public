"""Run a real Codex MCP host against a prepared isolated PVI environment.

The host performs all import/predict/publication writes. The runner only starts
and stops the backend and verifies the host's final claims through read APIs.
"""

import argparse
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import psutil

from services.agent.client import OPERATIONS, AgentClient
from services.agent.diagnostics import load_agent_settings
from services.desktop.runtime_controller import ROOT, RuntimeController

FIELDS = [
    "library_id",
    "preparation_id",
    "batch_id",
    "profile_id",
    "run_id",
    "prediction_job_id",
    "source_set_id",
    "publication_job_id",
    "query",
]
WRITES = [
    "register_library",
    "create_vocabulary",
    "create_profile",
    "prepare_import",
    "accept_import",
    "predict",
    "create_source_set",
    "activate_source_set",
]

HOST_TOOLS = [
    "pvi_operations",
    "pvi_readiness",
    "pvi_call",
    "pvi_register_library",
    "pvi_prepare_import",
    "pvi_preparation",
    "pvi_preparation_items",
    "pvi_accept_import",
    "pvi_batch",
    "pvi_batch_items",
    "pvi_preview_prediction",
    "pvi_predict",
    "pvi_prediction",
    "pvi_job",
    "pvi_search",
    "pvi_thumbnail",
    "pvi_resolve_operation",
]


def verify(client, claim, environment):
    """Reject optimistic/fabricated completion even if a host says success."""

    def require(value, reason):
        if not value:
            raise ValueError(reason)

    require(len(claim["asset_ids"]) == environment["sample_count"], "wrong asset count")
    require(len(set(claim["asset_ids"])) == len(claim["asset_ids"]), "duplicate assets")
    batch = client.call("batch", path={"batch_id": claim["batch_id"]})
    require(batch["ingest_state"] == "SUCCEEDED", "ingest incomplete")
    require(
        batch["library_id"] == claim["library_id"] and batch["preparation_id"] == claim["preparation_id"],
        "batch identity mismatch",
    )
    require(batch["counts"]["succeeded"] == environment["sample_count"], "batch count mismatch")
    assets = client.call(
        "batch_items", path={"batch_id": claim["batch_id"]}, query={"view": "assets", "limit": 200}
    )
    require(assets["next_cursor"] is None, "unexpected extra batch page")
    require(
        {row["asset_id"] for row in assets["items"]} == set(claim["asset_ids"]), "batch asset set mismatch"
    )
    require(
        {row["sha256"] for row in assets["items"]} == {row["sha256"] for row in environment["samples"]},
        "batch sample hashes mismatch",
    )
    run = client.call("prediction", path={"run_id": claim["run_id"]})
    require(run["state"] == "SUCCEEDED", "prediction incomplete")
    require(
        run["profile_id"] == claim["profile_id"] and run["job_id"] == claim["prediction_job_id"],
        "prediction identity mismatch",
    )
    require(run["asset_count"] == environment["sample_count"], "prediction count mismatch")
    items = client.call("prediction_items", path={"run_id": claim["run_id"]}, query={"limit": 200})
    require(
        items["next_cursor"] is None
        and {row["asset_id"] for row in items["items"] if row["state"] == "SUCCEEDED"}
        == set(claim["asset_ids"]),
        "prediction asset set mismatch",
    )
    for key in ["prediction_job_id", "publication_job_id"]:
        require(client.call("job", path={"job_id": claim[key]})["state"] == "SUCCEEDED", key + " incomplete")
    require(client.call("projection_readiness")["current"], "publication not current")
    context = client.call("source_context")
    require(context["source_set_id"] == claim["source_set_id"], "source set mismatch")
    require(
        any(
            member["profile_id"] == claim["profile_id"]
            and member["fingerprint"] == environment["model"]["fingerprint"]
            for member in context["members"]
        ),
        "model identity mismatch",
    )
    require(bool(claim["query"].strip()), "tag query missing")
    found = client.call(
        "search",
        body={
            "filters": {"library_ids": [claim["library_id"]]},
            "filter_query": claim["query"],
            "query_schema_version": 3,
            "label_scope": "EFFECTIVE",
            "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
            "limit": 50,
        },
    )
    ids = {item["asset_id"] for item in found["items"]}
    require(bool(ids) and ids <= set(claim["asset_ids"]), "tag query did not match imported assets")
    require(ids == set(claim["found_asset_ids"]), "host query claim differs from API")
    for sample in environment["samples"]:
        require(
            hashlib.sha256((Path(environment["source"]) / sample["name"]).read_bytes()).hexdigest()
            == sample["sha256"],
            "source changed",
        )
    return {
        "ingest": batch["ingest_state"],
        "prediction": run["state"],
        "publication": "CURRENT",
        "query_asset_ids": sorted(ids),
        "originals_unchanged": True,
    }


def verify_trace(path, keys, claim):
    """Require actual successful external MCP calls, not just the host's prose."""
    successful, operations, images, failures = [], set(), 0, []
    query_proven, thumbnail_proven = False, False
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("type") != "item.completed":
            continue
        item = event.get("item", {})
        if item.get("type") == "command_execution":
            raise ValueError("host used shell instead of the MCP-only acceptance path")
        if item.get("type") != "mcp_tool_call":
            continue
        tool = item["tool"]
        if item["server"] != "pvi" or tool not in HOST_TOOLS:
            raise ValueError("host called a tool outside the fixture allowlist")
        result = item.get("result") or {}
        if item.get("error") or item.get("status") != "completed" or result.get("isError"):
            failures.append(tool)
            continue
        content = result.get("content", [])
        payloads = [json.loads(v["text"]) for v in content if v.get("type") == "text"]
        if not payloads or (tool != "pvi_operations" and payloads[0].get("ok") is not True):
            failures.append(tool)
            continue
        successful.append(tool)
        arguments = item.get("arguments", {})
        if (
            tool == "pvi_search"
            and arguments.get("filter_query") == claim["query"]
            and arguments.get("label_scope") == "EFFECTIVE"
            and arguments.get("filters", {}).get("library_ids") == [claim["library_id"]]
        ):
            returned = {row["asset_id"] for row in payloads[0]["result"]["items"]}
            query_proven = returned == set(claim["found_asset_ids"]) and bool(returned)
        if (
            tool == "pvi_thumbnail"
            and arguments.get("request", {}).get("asset_id") in claim["found_asset_ids"]
        ):
            thumbnail_proven = any(v.get("type") == "image" for v in content)
        operation = arguments.get("operation") if tool == "pvi_call" else tool.removeprefix("pvi_")
        if operation in WRITES:
            supplied = arguments if tool == "pvi_call" else arguments.get("request", {})
            if supplied.get("operation_key") != keys[operation]:
                raise ValueError("host did not use the persisted operation key")
            operations.add(operation)
        images += sum(v.get("type") == "image" for v in content)
    if (
        set(WRITES) != operations
        or not {"pvi_search", "pvi_thumbnail", "pvi_operations"} <= set(successful)
        or not images
        or not query_proven
        or not thumbnail_proven
    ):
        raise ValueError("external host trace does not prove the complete workflow")
    return {
        "successful_tool_calls": len(successful),
        "write_operations": sorted(operations),
        "native_images": images,
        "failed_tool_calls": failures,
        "transcript_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
    }


def verify_receipts(client, claim, keys):
    identities = {
        "register_library": "library_id",
        "create_profile": "profile_id",
        "prepare_import": "preparation_id",
        "accept_import": "batch_id",
        "predict": "run_id",
        "create_source_set": "source_set_id",
    }
    for operation in WRITES:
        route = client.route(
            OPERATIONS[operation],
            {"source_set_id": claim["source_set_id"]} if operation == "activate_source_set" else {},
        )
        receipt = client.call(
            "resolve", body={"method": "POST", "path": route, "idempotency_key": keys[operation]}
        )
        if receipt["state"] != "FOUND":
            raise ValueError("missing host write receipt: " + operation)
        if (
            operation in identities
            and receipt["result"][identities[operation]] != claim[identities[operation]]
        ):
            raise ValueError("host claim differs from receipt: " + operation)
        if operation == "activate_source_set" and receipt["result"]["job_id"] != claim["publication_job_id"]:
            raise ValueError("publication job differs from receipt")
    return {"resolved_original_keys": len(WRITES)}


def audit_existing(destination):
    """Read-only re-verification of saved host evidence, with an owned backend lifecycle."""
    destination = Path(destination).resolve(strict=True)
    environment = json.loads((destination / "environment.json").read_text(encoding="utf-8"))
    claim = json.loads((destination / "host-claim.json").read_text(encoding="utf-8"))
    keys = json.loads((destination / "intent-keys.json").read_text(encoding="utf-8"))
    settings = load_agent_settings(environment["config"])
    if settings.data_dir != destination / "data":
        raise ValueError("configuration does not belong to the acceptance directory")
    controller = RuntimeController()
    try:
        start_owned(controller, settings, environment["config"])
        client = AgentClient(settings)
        return {
            "state": "HOST_WORKFLOW_VERIFIED",
            "verification": verify(client, claim, environment),
            "receipts": verify_receipts(client, claim, keys),
            "trace": verify_trace(destination / "host-events.jsonl", keys, claim),
        }
    finally:
        stop = stop_owned(controller, settings)
        if stop["state"] not in {"STOPPED", "NOT_STARTED"}:
            raise RuntimeError("owned backend cleanup was not confirmed")


def start_owned(controller, settings, config):
    if controller.probe(settings):
        raise ValueError("acceptance requires a stopped isolated backend")
    controller.start(Path(config), timeout=45)
    if controller.child is None:
        raise ValueError("backend started elsewhere; runner does not own it")


def stop_owned(controller, settings):
    if controller.child is None:
        return {"state": "NOT_STARTED"}
    if controller.child.poll() is not None:
        return {"state": "STOPPED" if not controller.probe(settings) else "STOP_FAILED"}
    return controller.stop(settings)


def prompt(environment, keys):
    return f"""You are the external agent accepting PVI. Use ONLY the pvi MCP tools for all business actions.
No shell, direct HTTP, Python, database access or filesystem reads. All source images are generated fixtures.
You are explicitly authorized to register/import ONLY {environment["source"]} (exactly 3 PNG images),
create a vocabulary/profile, run the registered WD model, publish its source set, search tags and view a thumbnail.
Operation keys have ALREADY been durably saved by the caller before launch: {json.dumps(keys)}.
Use the corresponding key for each write intent. Resolve unknown outcomes using the same key, never a new one.
Business JSON ok:false is an error even if MCP isError=false. Stop and explain any unrecoverable failure.

Perform this sequence yourself:
1. Discover pvi tools and pvi_readiness. pvi_call predictors supplies model fingerprint and label_manifest_hash.
2. pvi_call create_vocabulary body={{"version":"b3-host-v1","namespace":"b3-host","label_manifest_hash":<model hash>,"mappings":{{}}}}.
3. pvi_call create_profile with tagger_fingerprint, vocabulary_pack_version="b3-host-v1",
policy={{"thresholds":{{"general":0.35,"character":0.85,"rating":0.5}},"enabled_categories":["general","character","rating"],"mutual_exclusions":[["0","1","2","3"]],"margin":0.05}}.
4. Register the source library; prepare_import with returned library revision and selection
{{"include":[{{"relative_path":"","kind":"DIRECTORY","recursive":false}}]}}.
Read preparation until READY, inspect preparation_items and ensure exactly the 3 expected files.
5. accept_import using returned revision and manifest_hash, mode IMPORT_ONLY. Read batch until ingest_state SUCCEEDED.
Read batch_items view assets to get all 3 asset IDs.
6. preview_prediction with profile_id and all 3 explicit asset IDs, then predict using selection_id and expected_catalog_revision from catalog_revision.
Poll prediction and job until SUCCEEDED; record both IDs. Tasks are asynchronous, polling may be needed.
7. pvi_call create_source_set body={{"format_version":1,"aggregation_version":1,"conflict_groups":[],"members":[{{"source_id":<profile model_source_id>,"profile_id":<profile_id>}}]}}.
preview_source_set path={{"source_set_id":<id>}}, body={{"asset_ids":<3 ids>}}.
activate_source_set same path with body={{"selection_id":<preview>,"expected_activation_revision":<preview>,"expected_projection_id":<preview>,"confirm_partial":false}}.
Poll publication job SUCCEEDED and projection_readiness current=true.
8. pvi_call asset_tags path={{"asset_id":<one id>}}, query={{"limit":20}} to inspect actual predicted labels.
Choose an actual returned raw label name and construct filter_query raw_tag:<name> (quote the name if needed).
pvi_search filters={{"library_ids":[<id>]}}, label_scope=EFFECTIVE,
prediction_scope={{"selection":"ALL_ACTIVE","source_ids":[],"support":"ANY"}}, filter_query=<actual tag>, limit=50.
Require at least one imported asset in results. Call pvi_thumbnail for a result and actually inspect the native image.
9. Return final JSON with actual library_id, preparation_id, batch_id, profile_id, run_id,
prediction_job_id, source_set_id, publication_job_id, asset_ids, query, found_asset_ids.
Never claim inference accuracy or resource acceptance; this only verifies the operational chain.
"""


def run(destination, host, mcp_python, timeout=600, approve_fixture_tools=False):
    if not approve_fixture_tools:
        raise ValueError("Explicit --approve-fixture-tools is required for the isolated write acceptance")
    destination = Path(destination).resolve(strict=True)
    environment = json.loads((destination / "environment.json").read_text(encoding="utf-8"))
    settings = load_agent_settings(environment["config"])
    if settings.data_dir != destination / "data":
        raise ValueError("configuration does not belong to the acceptance directory")
    keys = {name: "b3-" + name.replace("_", "-") for name in WRITES}
    # Exclusive create prevents accidental second acceptance over partially mutated data.
    with (destination / "intent-keys.json").open("x", encoding="utf-8") as stream:
        json.dump(keys, stream, indent=2)
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            **{field: {"type": "string"} for field in FIELDS},
            **{
                field: {"type": "array", "items": {"type": "string"}}
                for field in ["asset_ids", "found_asset_ids"]
            },
        },
        "required": FIELDS + ["asset_ids", "found_asset_ids"],
    }
    schema_path = destination / "claim-schema.json"
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    host_prompt = prompt(environment, keys)
    (destination / "host-prompt.txt").write_text(host_prompt, encoding="utf-8")
    connection = {
        "command": str(Path(mcp_python).resolve(strict=True)),
        "args": ["-m", "services.cli.main", "agent", "mcp", "--config", environment["config"]],
        "cwd": str(ROOT),
        "env": {"PYTHONPATH": str(ROOT)},
        "startup_timeout_sec": 30,
        "tool_timeout_sec": 120,
    }
    command = [
        str(host),
        "exec",
        "--ignore-user-config",
        "--ephemeral",
        "--skip-git-repo-check",
        "-s",
        "read-only",
        "-C",
        str(destination),
        "-c",
        'approval_policy="never"',
        "--json",
        "--output-schema",
        str(schema_path),
        "-o",
        str(destination / "host-claim.json"),
    ]
    for key, value in connection.items():
        # JSON scalar/array syntax is also TOML; inline table env is expanded separately.
        if key == "env":
            for name, val in value.items():
                command.extend(["-c", f"mcp_servers.pvi.env.{name}={json.dumps(val)}"])
        else:
            command.extend(["-c", f"mcp_servers.pvi.{key}={json.dumps(value)}"])
    command.extend(["-c", "mcp_servers.pvi.enabled_tools=" + json.dumps(HOST_TOOLS)])
    for tool in HOST_TOOLS:
        command.extend(["-c", f'mcp_servers.pvi.tools.{tool}.approval_mode="approve"'])
    command.append("-")
    controller = RuntimeController()
    report = {
        "state": "FAILED",
        "host_version": subprocess.check_output([str(host), "--version"], text=True).strip(),
        "connection": connection,
        "claim": None,
        "verification": None,
    }
    start = time.monotonic()
    try:
        start_owned(controller, settings, environment["config"])
        with (
            (destination / "host-events.jsonl").open("w", encoding="utf-8") as out,
            (destination / "host-stderr.txt").open("w", encoding="utf-8") as err,
        ):
            child = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            try:
                child.communicate(host_prompt.encode("utf-8"), timeout=timeout)
            except subprocess.TimeoutExpired:
                process = psutil.Process(child.pid)
                for descendant in process.children(recursive=True):
                    descendant.terminate()
                child.kill()
                child.wait()
                raise RuntimeError("external host exceeded acceptance timeout") from None
        if child.returncode:
            raise RuntimeError("external host failed; inspect local stderr")
        claim = json.loads((destination / "host-claim.json").read_text(encoding="utf-8"))
        report["claim"] = claim
        report["verification"] = verify(AgentClient(settings), claim, environment)
        report["receipts"] = verify_receipts(AgentClient(settings), claim, keys)
        report["trace"] = verify_trace(destination / "host-events.jsonl", keys, claim)
        report["state"] = "HOST_WORKFLOW_VERIFIED"
    except Exception as exc:
        report["error"] = {"type": type(exc).__name__, "message": str(exc)}
        raise
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - start, 2)
        try:
            report["stop"] = stop_owned(controller, settings)
        except Exception as exc:
            report["stop"] = {"state": "STOP_FAILED", "error_type": type(exc).__name__}
            report["state"] = "FAILED"
        (destination / "acceptance.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if report["stop"]["state"] != "STOPPED":
        raise RuntimeError("backend cleanup was not confirmed; see acceptance report")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--host", type=Path, required=True)
    parser.add_argument("--mcp-python", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument(
        "--approve-fixture-tools",
        action="store_true",
        help="Approve only named PVI tools for this isolated fixture run; does not edit user config",
    )
    args = parser.parse_args()
    print(
        json.dumps(
            run(args.destination, args.host, args.mcp_python, args.timeout, args.approve_fixture_tools)
        )
    )
