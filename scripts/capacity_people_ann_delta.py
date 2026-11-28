"""Exercise the full bounded synthetic face delta against a restored ANN generation."""

import argparse
import json
from math import ceil
from pathlib import Path
from time import perf_counter
from urllib.error import HTTPError

from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import MAX_DELTA, active_pointer, delta_watermark
from pvi_core.platform.config import load_settings
from scripts.capacity_baseline_replay import ensure_current_schema
from scripts.capacity_catalog_bench import asset_id
from scripts.capacity_people_ann_service import desktop_session
from services.desktop.runtime_controller import write_profile


def stage_delta(settings, base_count):
    c = build(settings)
    try:
        with c.store.write() as tx:
            pointer = active_pointer(tx)
            assert pointer["count"] == base_count and delta_watermark(tx, pointer) == pointer["watermark"]
            conn = tx.connection
            box, portrait, feature = conn.execute(
                text("SELECT box,portrait,feature FROM people_faces WHERE id=:id"), {"id": asset_id(1) + "-1"}
            ).one()
            rows = [{"position": base_count + i - 1, "id": asset_id(i) + "-2", "asset": asset_id(i)}
                    for i in range(1, MAX_DELTA + 1)]
            insert = text("INSERT INTO people_faces(position,id,asset_id,box,portrait,feature) "
                          "VALUES (:position,:id,:asset,:box,:portrait,:feature)")
            conn.execute(insert, [row | {"box": box, "portrait": portrait, "feature": feature} for row in rows])
            assert delta_watermark(tx, pointer) - pointer["watermark"] == MAX_DELTA
        try:
            with c.store.write() as tx:
                tx.connection.execute(insert, {"position": base_count + MAX_DELTA, "id": asset_id(1) + "-3",
                                               "asset": asset_id(1), "box": box, "portrait": portrait, "feature": feature})
                delta_watermark(tx, pointer)
        except PVIError as exc:
            assert exc.code == "PEOPLE_ANN_REBUILD_REQUIRED"
        else:
            raise AssertionError("Expected one observation over the budget to require a rebuild")
        with c.store.read() as tx:
            assert delta_watermark(tx, pointer) - pointer["watermark"] == MAX_DELTA
        return pointer, {row["id"] for row in rows}
    finally:
        c.store.engine.dispose()


def read_staged_delta(settings, base_count):
    c = build(settings)
    try:
        with c.store.read() as tx:
            pointer = active_pointer(tx)
            assert pointer["count"] == base_count and delta_watermark(tx, pointer) - pointer["watermark"] == MAX_DELTA
            expected = {asset_id(i) + "-2" for i in range(1, MAX_DELTA + 1)}
            actual = set(tx.connection.execute(text(
                "SELECT id FROM people_faces WHERE position>=:position AND feature=("
                "SELECT feature FROM people_faces WHERE id=:anchor)"
            ), {"position": base_count, "anchor": asset_id(1) + "-1"}).scalars())
            assert actual == expected
            return pointer, actual
    finally:
        c.store.engine.dispose()


def run(backup, config, target, count, queries):
    target.mkdir()
    settings = load_settings(config).model_copy(update={"data_dir": target / "data"})
    started = perf_counter()
    maintenance().restore(backup, settings.data_dir)
    restored = perf_counter() - started
    started = perf_counter()
    ensure_current_schema(write_profile(settings, target / "local.toml"))
    migrated = perf_counter() - started
    pointer, delta = stage_delta(settings, count)
    report = {"base_faces": count, "delta_limit": MAX_DELTA, "synthetic": True,
              "restore_seconds": restored, "upgrade_seconds": migrated,
              "queries": [], "over_budget_rejected_and_rolled_back": True}
    verify(target / "desktop", settings, pointer, delta, target / "result.json", report, queries)


def verify(desktop, settings, pointer, delta, result, report, queries):
    result.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    with desktop_session(desktop, settings, "PVI.pyw") as (get, status, launch):
        report.update(schema=status["schema"], launch_seconds=launch)
        anchor = asset_id(1) + "-1"
        copies = delta | {anchor}
        for index in range(queries):
            query = anchor if index % 2 == 0 else asset_id(MAX_DELTA) + "-2"
            started = perf_counter()
            try:
                body = get("/api/pvi/people-neighbors", face=query, limit=32)
            except HTTPError as exc:
                error = json.load(exc)
                report["queries"].append({"status": exc.code, "seconds": perf_counter() - started,
                                          "error": error.get("error", {}).get("code") or error.get("code")})
                result.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
                raise
            elapsed = perf_counter() - started
            assert body["generation"] == pointer["generation"]
            assert body["delta"] == MAX_DELTA and body["candidate_mode"] == "approximate" and body["truncated"]
            items = body["items"]
            identities = [row["face_id"] for row in items]
            expected = sorted(copies - {query})[:32]
            sample = {"status": 200, "seconds": elapsed, "sha256": checksum(body),
                      "query_is_existing_face": query == anchor, "candidates_agree": identities == expected}
            report["queries"].append(sample)
            if identities != expected or any(abs(row["distance"]) >= 0.00001 for row in items):
                report["failing_candidates"] = items
                result.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
                raise AssertionError("Expected the known identical embeddings to rank first")
            tree = body["local_tree"]
            assert tree["faces"] == [query, *[row["face_id"] for row in items]]
            assert len(tree["merges"]) == 32 and tree["merges"][-1][-1] == 33
            assert all(abs(merge[2]) < 0.00001 for merge in tree["merges"])
        results = [sample["sha256"] for sample in report["queries"]]
        assert len(set(results[::2])) == len(set(results[1::2])) == 1
    report["cold_seconds"] = report["queries"][0]["seconds"]
    warm = sorted(sample["seconds"] for sample in report["queries"][1:])
    report["warm_p50_p95_p99_seconds"] = [warm[ceil(len(warm) * fraction) - 1] for fraction in (.50, .95, .99)]
    result.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


def resume(target, output, count, queries):
    settings = load_settings(target / "local.toml")
    report = json.loads((target / "result.json").read_bytes())
    assert report["base_faces"] == count and report["over_budget_rejected_and_rolled_back"]
    report["queries"] = []
    pointer, delta = read_staged_delta(settings, count)
    output.mkdir()
    verify(output / "desktop", settings, pointer, delta, output / "result.json", report, queries)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--count", type=int, default=2_000_000)
    parser.add_argument("--resume-to", type=Path, help="Check the already staged fixture and save another verification")
    parser.add_argument("--queries", type=int, default=10)
    args = parser.parse_args()
    if args.count < MAX_DELTA:
        parser.error("Need an existing synthetic ANN ledger with at least 4096 faces")
    if args.queries < 2:
        parser.error("Need at least two requests to cover both bidirectional queries")
    if args.resume_to:
        resume(args.target.resolve(), args.resume_to.resolve(), args.count, args.queries)
    else:
        run(args.backup.resolve(), args.config.resolve(), args.target.resolve(), args.count, args.queries)
