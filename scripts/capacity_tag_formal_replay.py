"""Verify exact ordered tag search above the former candidate limit through the formal transports."""

import argparse
import asyncio
import json
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from threading import Event
from time import monotonic, perf_counter, sleep
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.source_publication_input import MARKER
from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import load_settings
from pvi_core.workflows.catalog_query import CatalogQuery
from pvi_core.workflows.catalog_query_types import CatalogRequest
from scripts.capacity_baseline_replay import ensure_current_schema
from scripts.capacity_catalog_bench import asset_id
from services.desktop.runtime_controller import RuntimeController, write_profile


async def mcp_search(profile, rule):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "services.cli.main", "agent", "mcp", "--config", str(profile), "--read-only"],
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            answer = await session.call_tool("pvi_call", {"operation": "search", "body": rule})
            value = answer.structuredContent or json.loads(answer.content[0].text)
            assert value["ok"], value.get("error")
            return value["result"]


def append_unknown(settings, root, count):
    root.mkdir()
    c = build(settings)
    try:
        with c.store.write() as tx:
            library = c.assets.register(tx, str(root), "Unknown coverage")
        for start in range(0, count, 4096):
            assets = [asset_id(i + 2_000_000) for i in range(start, min(count, start + 4096))]
            rows = [
                dict(
                    id=identity,
                    sha=f"{int(identity[-12:], 16):064x}",
                    path=str(root / (identity + ".png")),
                    library=library["library_id"],
                )
                for identity in assets
            ]
            with c.store.write() as tx:
                tx.connection.execute(
                    text(
                        "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) "
                        "VALUES(:id,:sha,'PNG',32,32,'2026-02-01T00:00:00+00:00')"
                    ),
                    rows,
                )
                tx.connection.execute(
                    text("INSERT INTO asset_visibility(asset_id,hidden) VALUES (:id,0)"), rows
                )
                tx.connection.execute(
                    text(
                        "INSERT INTO asset_files(file_id,asset_id,library_id,normalized_path,status,size) "
                        "VALUES(:id,:id,:library,:path,'AVAILABLE',256)"
                    ),
                    rows,
                )
        with c.store.write() as tx:
            c.store.bump(tx)
    finally:
        c.store.engine.dispose()


def run(seed, target, port, unknown_added):
    target.mkdir()
    settings = load_settings(seed / "local.toml")
    settings = settings.model_copy(
        update={
            "data_dir": target / "data",
            "api": settings.api.model_copy(update={"port": port}),
        }
    )
    maintenance().restore(seed / "backup", settings.data_dir)
    profile = write_profile(settings, target / "local.toml")
    ensure_current_schema(profile)
    append_unknown(settings, target / "synthetic", unknown_added)
    fixture = json.loads((seed / "fixture.json").read_text(encoding="utf8"))
    requested = dict(
        filter_query='raw_tag:"test_shape" AND NOT raw_tag:"blue_sky"',
        query_schema_version=3,
        limit=42,
        label_scope="EFFECTIVE",
        prediction_scope=dict(
            selection="FIXED_SOURCES",
            source_ids=[fixture["members"][0]["source_id"]],
            support="ANY",
        ),
    )
    request_file = target / "request.json"
    request_file.write_text(json.dumps({"body": requested}), encoding="utf8")
    report = {"asset_scope": fixture["visible"] + unknown_added, "added_unknown": unknown_added}
    compare_formal(target, target / "result.json", report)


def compare_formal(target, evidence, report, *, requested=None, terms=None, expected=None, home_source="wd"):
    if evidence.exists():
        raise FileExistsError(evidence)
    profile = target / "local.toml"
    settings = load_settings(profile)
    request_file = target / "request.json"
    if requested is None:
        requested = json.loads(request_file.read_text(encoding="utf8"))["body"]
    else:
        request_file = evidence.with_suffix(".request.json")
        request_file.write_text(json.dumps({"body": requested}), encoding="utf8")
    if terms is None:
        terms = [
            {"field": "raw_tag", "value": tag, "group": group}
            for tag, group in (("test_shape", "include"), ("blue_sky", "exclude"))
        ]
    if expected is None:
        expected = (1000, 8000 + report["added_unknown"])
    runtime = RuntimeController()
    try:
        starting = perf_counter()
        runtime.start(profile, timeout=90)
        ready_by = monotonic() + 30
        while monotonic() < ready_by:
            ready = runtime.probe(settings)
            if ready and ready["status"]["worker_online"]:
                break
            sleep(0.2)
        else:
            raise RuntimeError("Worker did not come online during formal verification")
        report["startup_and_worker_ready_s"] = perf_counter() - starting
        session = json.loads((settings.data_dir / "runtime/session.json").read_text(encoding="utf8"))
        url, token = session["url"], session["token"]
        opener = build_opener(HTTPCookieProcessor())
        with opener.open(
            Request(
                url + "/ui-session",
                method="POST",
                headers={
                    "Origin": url,
                    "Authorization": "Bearer " + token,
                },
            ),
            timeout=30,
        ):
            pass
        when = perf_counter()
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "services.cli.main",
                "agent",
                "call",
                "search",
                "--config",
                str(profile),
                "--input",
                str(request_file),
            ],
            encoding="utf8",
            capture_output=True,
            check=False,
        )
        if process.returncode:
            try:
                error = json.loads(process.stdout).get("error", {})
            except ValueError:
                error = {}
            raise RuntimeError(f"CLI verification failed: {error.get('code', process.returncode)}")
        cli = json.loads(process.stdout)["result"]
        report["cli_s"] = perf_counter() - when
        when = perf_counter()
        mcp = asyncio.run(mcp_search(profile, requested))
        report["mcp_s"] = perf_counter() - when
        when = perf_counter()
        state = json.dumps(dict(tab="tags", source=home_source, terms=json.dumps(terms),
                                offset=requested.get("page_offset", 0)))
        with opener.open(url + "/api/pvi/library-items?" + urlencode({"state": state}), timeout=30) as reply:
            home = json.load(reply)
        report["home_s"] = perf_counter() - when
        ordered = [item["asset_id"] for item in cli["items"]]
        assert (
            ordered == [item["asset_id"] for item in mcp["items"]] == [item["id"] for item in home["items"]]
        )
        assert cli["count"] == mcp["count"] == home["total_count"] == expected[0]
        assert (
            cli["query_unknown_count"]
            == mcp["query_unknown_count"]
            == home["unknown"]
            == expected[1]
        )
        report.update(ordered_page_agrees=True, ordered_asset_sha256=checksum(ordered),
                      hits=home["total_count"], unknown=home["unknown"])
    except BaseException:
        with suppress(PVIError):
            runtime.stop(settings)
        raise
    else:
        runtime.stop(settings)
    with evidence.open("x", encoding="utf8") as output:
        output.write(json.dumps(report, indent=2) + "\n")
    return report


def republish(target, evidence=None):
    evidence = evidence or target / "republish.json"
    if evidence.exists():
        raise FileExistsError(evidence)
    settings = load_settings(target / "local.toml")
    report = json.loads((target / "result.json").read_text(encoding="utf8"))
    request = json.loads((target / "request.json").read_text(encoding="utf8"))["body"]
    c = build(settings)
    try:
        clock = perf_counter()
        with c.store.write() as tx:
            assert (
                tx.connection.execute(
                    text("SELECT count(*) FROM jobs WHERE state IN ('QUEUED','RUNNING')")
                ).scalar_one()
                == 0
            )
            pointer = c.tags.sources.pointer(tx)
            frozen = c.source_sets.freeze(tx, pointer["source_set_id"])
            build_job = c.source_sets.queue(tx, frozen)
        job = c.jobs.claim("capacity-sparse-republish")
        assert job["job_id"] == build_job["job_id"]
        c.source_sets.run(job, Event())
        with c.store.read() as tx:
            completed = c.jobs.get(tx, job["job_id"])
            assert completed["state"] == "SUCCEEDED", completed["error"]
            projection = c.tag_governance.projection(tx)
            observed = CatalogQuery(c.store, c.assets, c.tag_projection).execute(
                tx,
                CatalogRequest.model_validate(request).model_dump(mode="json"),
            )
            assert (observed["count"], observed["query_unknown_count"]) == (report["hits"], report["unknown"])
            coverage = projection["data"]["publication_coverage"]
            # Publication covers the catalog's hidden sentinel as well as the visible query scope.
            assert coverage["total_assets"] == report["asset_scope"] + 1
            assert all(source["UNPROCESSED"] >= report["added_unknown"] for source in coverage["sources"])
        report.update(
            published_assets=len(frozen["assets"]),
            implicit_unprocessed=frozen["implicit_unprocessed"],
            total_publication_assets=coverage["total_assets"],
            republish_s=perf_counter() - clock,
        )
    finally:
        c.store.engine.dispose()
    with evidence.open("x", encoding="utf8") as output:
        output.write(json.dumps(report, indent=2) + "\n")


def restore_publication(source, target):
    request = json.loads((source / "request.json").read_text(encoding="utf8"))["body"]
    body = CatalogRequest.model_validate(request).model_dump(mode="json")

    def snapshot(c):
        with c.store.read() as tx:
            projection = c.tags.sources.pointer(tx)["projection_id"]
            (row,) = c.source_sets.pub.build_records(tx, projection_id=projection)
            assert MARKER in json.loads(row["input_json"])
            value = CatalogQuery(c.store, c.assets, c.tag_projection).execute(tx, body)
            return {
                "projection_id": projection,
                "logical_input_sha256": checksum(c.source_sets.pub.frozen_input(tx, row)),
                "hits": value["count"],
                "unknown": value["query_unknown_count"],
                "ordered_page_sha256": checksum([item["asset_id"] for item in value["items"]]),
            }

    target.mkdir()
    settings = load_settings(source / "local.toml")
    service = maintenance()
    original = build(settings)
    try:
        before = snapshot(original)
        clock = perf_counter()
        service.backup(original.store, settings.data_dir, target / "backup")
        backup_s = perf_counter() - clock
    finally:
        original.store.engine.dispose()

    copied_settings = settings.model_copy(update={"data_dir": target / "restored"})
    clock = perf_counter()
    service.restore(target / "backup", copied_settings.data_dir)
    restore_s = perf_counter() - clock
    copied = build(copied_settings)
    try:
        assert before == snapshot(copied)
    finally:
        copied.store.engine.dispose()
    report = {**before, "backup_s": backup_s, "restore_s": restore_s}
    (target / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed", type=Path, help="Completed capacity_baseline_replay --offline-only directory")
    parser.add_argument("target", type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--unknown", type=int, default=100_000)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--republish-existing", action="store_true")
    mode.add_argument("--restore-to", type=Path)
    mode.add_argument("--compare-to", type=Path)
    parser.add_argument("--republish-evidence", type=Path)
    args = parser.parse_args()
    if args.republish_existing:
        republish(args.target.resolve(), args.republish_evidence)
        sys.exit(0)
    if args.restore_to:
        restore_publication(args.target.resolve(), args.restore_to.resolve())
        sys.exit(0)
    if args.compare_to:
        report = json.loads((args.target / "result.json").read_text(encoding="utf8"))
        compare_formal(args.target.resolve(), args.compare_to.resolve(), report)
        sys.exit(0)
    if args.port is None:
        parser.error("A new fixture requires --port")
    if args.unknown < 1:
        parser.error("--unknown must be positive")
    run(args.seed.resolve(), args.target.resolve(), args.port, args.unknown)
