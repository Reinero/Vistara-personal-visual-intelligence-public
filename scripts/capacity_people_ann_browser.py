"""Exercise the real Szuru people dialog and ANN recovery on the four-face trial backup."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from time import perf_counter

from sqlalchemy import text

from pvi_core.bootstrap.container import maintenance, maintenance_store
from pvi_core.platform.config import APIConfig, Settings
from scripts.capacity_baseline_replay import ensure_current_schema
from services.desktop.runtime_controller import RuntimeController, write_profile


async def candidate_mcp(profile, query):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "services.cli.main", "agent", "mcp", "--config", str(profile), "--read-only"],
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            answer = await session.call_tool("pvi_call", {"operation": "people_neighbors", "query": query})
            value = answer.structuredContent or json.loads(answer.content[0].text)
            assert value["ok"], value.get("error")
            return value["result"]


def cli_and_mcp(profile, directory, expected):
    query = {"face": expected["local_tree"]["faces"][0], "limit": 32}
    request = directory / "candidate-query.json"
    request.write_text(json.dumps({"query": query}), encoding="utf8")
    run_cli = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "services.cli.main",
            "agent",
            "call",
            "people_neighbors",
            "--config",
            str(profile),
            "--input",
            str(request),
        ],
        encoding="utf8",
    )
    assert json.loads(run_cli)["result"] == asyncio.run(candidate_mcp(profile, query)) == expected


def replay(seed, target, port, indexed_page, compare_transports):
    service = maintenance()
    runtime = RuntimeController()
    target.mkdir()
    records = []
    for index, (entry, width) in enumerate(((".", 1200), ("PVI.pyw", 720))):
        directory = target / f"run-{index}"
        directory.mkdir()
        settings = Settings(data_dir=directory / "data", api=APIConfig(port=port + index))
        profile = write_profile(settings, directory / "local.toml")
        start = perf_counter()
        restored = service.restore(seed, settings.data_dir)
        restore_seconds = perf_counter() - start
        ensure_current_schema(profile)
        if index == 0:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "services.cli.main",
                    "people",
                    "rebuild-candidates",
                    "--config",
                    str(profile),
                ],
                check=True,
            )
            store = maintenance_store(settings)
            seed = target / "candidate-backup"
            start = perf_counter()
            try:
                if indexed_page:
                    with store.write() as tx:
                        tx.connection.execute(text("UPDATE people_index SET distances=X''"))
                backed_up = service.backup(store, settings.data_dir, seed)
            finally:
                store.engine.dispose()
            backup_seconds = perf_counter() - start
        started = perf_counter()
        env = dict(os.environ, LOCALAPPDATA=str(directory / "launcher"))
        try:
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import runpy,sys,tkinter.messagebox,traceback,webbrowser;"
                    "webbrowser.open=lambda _:True;tkinter.messagebox.showerror=lambda *_:traceback.print_exc();"
                    "entry=sys.argv[1];sys.argv=sys.argv[1:];runpy.run_path(entry,run_name='__main__')",
                    entry,
                    "--config",
                    str(profile),
                ],
                check=True,
                env=env,
            )
            seconds = perf_counter() - started
            status = runtime.probe(settings)["status"]
            assert status["web_client"] == "szurubooru"
            proof = subprocess.check_output(
                ["node", "tests/szuru_people_ann.cjs", str(directory), str(width), str(indexed_page).lower()],
                env=os.environ,
                text=True,
            )
            record = json.loads(proof)
            if compare_transports:
                cli_and_mcp(profile, directory, record["result"])
                record["cli_mcp_candidates_equal"] = True
        finally:
            runtime.stop(settings)
        canonical = json.dumps(record.pop("result"), sort_keys=True).encode()
        records.append(
            dict(
                record,
                entry=entry,
                schema=status["schema"],
                launch_seconds=seconds,
                restore_seconds=restore_seconds,
                restored_files=restored["file_count"],
                candidate_sha256=hashlib.sha256(canonical).hexdigest(),
            )
        )
    assert records[0]["candidate_sha256"] == records[1]["candidate_sha256"]
    return {"runs": records, "backup_files": backed_up["file_count"], "backup_seconds": backup_seconds}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--port", type=int, default=48885)
    parser.add_argument(
        "--indexed-page", action="store_true", help="Exercise the candidate-only view on the copy"
    )
    parser.add_argument(
        "--compare-transports", action="store_true", help="Compare browser, CLI and MCP candidates"
    )
    args = parser.parse_args()
    result = replay(
        args.seed.resolve(), args.target.resolve(), args.port, args.indexed_page, args.compare_transports
    )
    (args.target / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
