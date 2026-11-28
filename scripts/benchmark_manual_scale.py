"""Bounded, fresh-store capacity evidence for manual albums, never original image IO.

Public runs always allocate new OS-temp stores. Each seed and measurement uses a
separate process; first-request measurements are process-cold, not OS-cache-cold.
"""

import argparse
import gc
import hashlib
import json
import math
import platform
import queue
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil
from fastapi.testclient import TestClient
from sqlalchemy import text

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import now, uid
from pvi_core.platform.adapters.manual_backup import validate_manual_albums
from pvi_core.platform.adapters.selection_usage_backup import validate_selection_owners
from pvi_core.platform.config import Settings
from scripts.benchmark_fixed_selection import seed as seed_assets
from services.api.app import create_app
from services.worker.main import run_worker

REPO = Path(__file__).resolve().parents[1]
MATRIX = {
    "L1": {"albums": 1, "members_per_album": 1000, "extra_events_per_album": 1000},
    "L2": {"albums": 1, "members_per_album": 1000, "extra_events_per_album": 10000},
    "L3": {"albums": 1, "members_per_album": 10000, "extra_events_per_album": 10000},
    "M1": {
        "albums": 10,
        "members_per_album": 1000,
        "extra_events_per_album": 104,
        "requested_extra_events_per_album": 100,
    },
    "M2": {
        "albums": 10,
        "members_per_album": 10000,
        "extra_events_per_album": 104,
        "requested_extra_events_per_album": 100,
    },
    "M3": {
        "albums": 10,
        "members_per_album": 1000,
        "extra_events_per_album": 104,
        "requested_extra_events_per_album": 100,
        "asset_distribution": "disjoint",
    },
    "SMOKE": {
        "albums": 2,
        "members_per_album": 8,
        "extra_events_per_album": 16,
        "asset_distribution": "disjoint",
    },
}
SAMPLES = 100
READ_MS, CONTROL_MS = 3000, 2000
CASE_SECONDS, CALL_SECONDS, BACKUP_SECONDS = 900, 30, 120
RSS_LIMIT_MIB = 2048
MIX = ("RENAME", "MOVE", "RENAME", "MOVE", "RENAME", "RENAME", "ARCHIVE", "RESTORE")


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def announce(**data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def fingerprints():
    paths = [Path(__file__).resolve(), REPO / "scripts" / "benchmark_fixed_selection.py"]
    for directory in ("pvi_core", "services", "migrations"):
        paths.extend((REPO / directory).rglob("*.py"))
    return {p.relative_to(REPO).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


def guarded_root(value):
    root = Path(value).resolve()
    assert root.parent == Path(tempfile.gettempdir()).resolve() and root.name.startswith("pvi-manual-scale-")
    marker = json.loads((root / "synthetic-scale-marker.json").read_text(encoding="utf-8"))
    assert marker["synthetic_only"] is True and marker["case"] in MATRIX
    return root, marker


def settings(root):
    return Settings(data_dir=root / "data", modules={"collections": True})


def deny_originals(c):
    def forbidden(*args, **kwargs):
        raise AssertionError("original access and filesystem discovery are forbidden")

    c.assets.original = forbidden
    c.assets.walk = forbidden


def prepare(c, *, asset=None, assets=None):
    with c.store.write() as tx:
        value = c.selections.prepare(
            tx,
            {
                "selection_schema_version": 1,
                "scope": "EXPLICIT_IDS" if asset or assets else "ALL_MATCHING",
                "query": BrowseFilters(formats=["PNG"]).model_dump(),
                "asset_ids": [asset] if asset else assets or [],
                "page_cursor": None,
                "page_limit": 30,
                "expected_store_id": c.store.local_user(tx),
                "expected_catalog_revision": c.store.revision(tx),
                "expected_asset_user_revision": c.store.revision(tx, "asset_user"),
            },
        )
    run_worker(c, once=True)
    with c.store.read() as tx:
        result = c.selections.get(tx, value["selection_id"])
    assert result["state"] == "READY", result
    return result


def batch_body(album, selection):
    return {
        "member_batch_schema_version": 1,
        "album_id": album["album_id"],
        "expected_album_revision": album["revision"],
        "selection_id": selection["selection_id"],
        "snapshot_checksum": selection["snapshot_checksum"],
        "expected_selection_revision": selection["revision"],
        "operation": "ADD",
    }


def fill_album(c, album, selection, batch):
    """Bulk synthetic fixture; every row obeys the real immutable format/graph.

    Fixture construction is excluded from user-operation latency and is not a
    throughput claim. The complete seed is validated before measurement.
    """
    stamp = now()
    with c.store.write() as tx:
        prior = tx.connection.execute(
            text("SELECT event_id FROM manual_album_events WHERE album_id=:a"), {"a": album["album_id"]}
        ).scalar_one()
        snapshot = c.selections.selection_snapshot(tx, selection["selection_id"])
        events, members, results = [], [], []
        for n, item in enumerate(snapshot["items"]):
            event = {
                "format_version": 1,
                "event_id": uid(),
                "album_id": album["album_id"],
                "revision": n + 2,
                "previous_event_id": prior,
                "kind": "ADD",
                "created_at": stamp,
                "asset_id": item["asset_id"],
                "sha256": item["sha256"],
                "old_ordinal": None,
                "new_ordinal": n,
                "member_batch_id": batch["batch_id"],
                "attempt_id": batch["latest_attempt_id"],
            }
            events.append(event | {"data_json": canonical(event), "checksum": checksum(event)})
            members.append(
                {
                    "album_id": album["album_id"],
                    "asset_id": item["asset_id"],
                    "ordinal": n,
                    "last_event_id": event["event_id"],
                }
            )
            result = {
                "format_version": 1,
                "attempt_id": batch["latest_attempt_id"],
                "batch_id": batch["batch_id"],
                "album_id": album["album_id"],
                "asset_id": item["asset_id"],
                "outcome": "SUCCESS",
                "reason_code": None,
                "event_id": event["event_id"],
                "created_at": stamp,
                "album_revision_before": n + 1,
                "album_revision_after": n + 2,
            }
            results.append(result | {"data_json": canonical(result), "checksum": checksum(result)})
            prior = event["event_id"]
        tx.connection.execute(
            text(
                "INSERT INTO manual_album_events(event_id,album_id,revision,previous_event_id,kind,data_json,checksum) VALUES(:event_id,:album_id,:revision,:previous_event_id,:kind,:data_json,:checksum)"
            ),
            events,
        )
        tx.connection.execute(
            text("INSERT INTO manual_album_members VALUES(:album_id,:asset_id,:ordinal,:last_event_id)"),
            members,
        )
        tx.connection.execute(
            text(
                "INSERT INTO manual_member_results VALUES(:attempt_id,:asset_id,:batch_id,:outcome,:reason_code,:event_id,:data_json,:checksum)"
            ),
            results,
        )
        tx.connection.execute(
            text("UPDATE manual_albums SET revision=:r,updated_at=:t WHERE album_id=:a"),
            {"r": len(events) + 1, "t": stamp, "a": album["album_id"]},
        )
        tx.connection.execute(
            text("UPDATE jobs SET state='SUCCEEDED',checkpoint_json=:d WHERE job_id=:j"),
            {
                "d": json.dumps({"stage": "ADD", "processed": len(events), "total": len(events)}),
                "j": batch["job_id"],
            },
        )
        c.manual_member_batches.records.bump(tx, batch["batch_id"])
    return [i["asset_id"] for i in snapshot["items"]]


def seed_case(root, case):
    config = MATRIX[case]
    c = build(settings(root), initialize=True)
    deny_originals(c)
    albums = []
    tick = time.perf_counter()
    try:
        unique_count = config["members_per_album"] * (
            config["albums"] if config.get("asset_distribution") == "disjoint" else 1
        )
        seed_assets(c, root, unique_count, 0)
        for number in range(config["albums"]):
            with c.store.write() as tx:
                album = c.manual_albums.create(tx, {"name": f"scale-album-{number:02d}"})
            ids = (
                [
                    f"bench-asset-{n:05d}"
                    for n in range(
                        number * config["members_per_album"], (number + 1) * config["members_per_album"]
                    )
                ]
                if config.get("asset_distribution") == "disjoint"
                else None
            )
            selection = prepare(c, assets=ids)
            with c.store.write() as tx:
                batch = c.manual_member_batches.create(tx, batch_body(album, selection))
            order = fill_album(c, album, selection, batch)
            current_name = album["name"]
            with c.store.write() as tx:
                prior = tx.connection.execute(
                    text(
                        "SELECT event_id FROM manual_album_events WHERE album_id=:a ORDER BY revision DESC LIMIT 1"
                    ),
                    {"a": album["album_id"]},
                ).scalar_one()
                extras, last_move, state = [], None, "ACTIVE"
                for index in range(config["extra_events_per_album"]):
                    kind = MIX[index % len(MIX)]
                    if kind == "RENAME":
                        new_name = f"scale-{number:02d}-revision-{index:05d}"
                        extra = {"old_name": current_name, "new_name": new_name}
                        current_name = new_name
                    elif kind == "MOVE":
                        extra = {
                            "action": "MOVE",
                            "asset_id": order[-1],
                            "before_asset_id": order[0],
                            "old_ordinal": len(order) - 1,
                            "old_target_ordinal": 0,
                        }
                        order = [order[-1]] + order[:-1]
                    else:
                        target_state = "ARCHIVED" if kind == "ARCHIVE" else "ACTIVE"
                        extra = {"old_state": state, "new_state": target_state}
                        state = target_state
                    event = {
                        "format_version": 2 if kind == "MOVE" else 1,
                        "event_id": uid(),
                        "album_id": album["album_id"],
                        "revision": 2 + config["members_per_album"] + index,
                        "previous_event_id": prior,
                        "kind": kind,
                        "created_at": now(),
                    } | extra
                    extras.append(event | {"data_json": canonical(event), "checksum": checksum(event)})
                    prior = event["event_id"]
                    if kind == "MOVE":
                        last_move = prior
                # Historical fixture construction is not a performance sample:
                # publish its final projection once, then replay the full graph.
                tx.connection.execute(
                    text(
                        "INSERT INTO manual_album_events(event_id,album_id,revision,previous_event_id,kind,data_json,checksum) VALUES(:event_id,:album_id,:revision,:previous_event_id,:kind,:data_json,:checksum)"
                    ),
                    extras,
                )
                tx.connection.execute(
                    text(
                        "UPDATE manual_albums SET name=:n,state=:s,revision=:r,updated_at=:t WHERE album_id=:a"
                    ),
                    {
                        "n": current_name,
                        "s": state,
                        "r": extras[-1]["revision"],
                        "t": extras[-1]["created_at"],
                        "a": album["album_id"],
                    },
                )
                if last_move:
                    tx.connection.execute(
                        text("DELETE FROM manual_album_members WHERE album_id=:a"), {"a": album["album_id"]}
                    )
                    tx.connection.execute(
                        text("INSERT INTO manual_album_members VALUES(:a,:i,:o,:e)"),
                        [
                            {"a": album["album_id"], "i": asset, "o": rank, "e": last_move}
                            for rank, asset in enumerate(order)
                        ],
                    )
                assert state == "ACTIVE"
            # Multiples of 100 may end at MOVE, but ARCHIVE is immediately paired
            # at positions 6/7. Every configured count ends with ACTIVE state.
            albums.append(
                {
                    "album_id": album["album_id"],
                    "revision": 1 + config["members_per_album"] + config["extra_events_per_album"],
                    "order": order,
                }
            )
            announce(event="seed_album_done", case=case, albums_done=number + 1)
        validate_manual_albums(c.store.path)
        validate_selection_owners(c.store.path)
        with c.store.read() as tx:
            actual = {
                table: tx.connection.execute(text("SELECT count(*) FROM " + table)).scalar_one()
                for table in (
                    "assets",
                    "manual_albums",
                    "manual_album_members",
                    "manual_album_events",
                    "manual_member_results",
                )
            }
            kinds = dict(
                tx.connection.execute(
                    text("SELECT kind,count(*) FROM manual_album_events GROUP BY kind")
                ).all()
            )
        assert actual["manual_album_members"] == config["albums"] * config["members_per_album"]
        digest = hashlib.sha256()
        with c.store.read() as tx:
            for row in tx.connection.execute(
                text(
                    "SELECT album_id,revision,data_json,checksum FROM manual_album_events ORDER BY album_id,revision"
                )
            ):
                digest.update(canonical(list(row)).encode() + b"\n")
        manifest = {
            "case": case,
            "seed_method": "bulk immutable fact/attempt/result fixtures and final membership projections; full event replay and owner validation before measurement; not mutation throughput",
            "seed_event_rows_sha256": digest.hexdigest(),
            "configuration": config,
            "albums": albums,
            "actual_seed_counts": actual,
            "event_kinds": kinds,
            "seed_seconds": time.perf_counter() - tick,
            "validated": True,
        }
        save(root / "seed.json", manifest)
        announce(event="seed_done", case=case, actual=actual)
    finally:
        c.store.engine.dispose()


def distribution(values, budget, requested=SAMPLES):
    if not values:
        return {"samples": 0, "requested_samples": requested, "status": "NOT_COMPLETED", "raw_ms": []}
    exceeded = sum(value > budget for value in values)
    complete = len(values) == requested
    impossible = exceeded > requested - math.ceil(requested * 0.95)
    return {
        "preflight_only": requested < SAMPLES,
        "samples": len(values),
        "requested_samples": requested,
        "raw_ms": values,
        "budget_ms": budget,
        "over_budget": exceeded,
        "p95_ms": sorted(values)[math.ceil(len(values) * 0.95) - 1],
        "max_ms": max(values),
        "status": "PREFLIGHT_ONLY"
        if requested < SAMPLES
        else "PASS"
        if complete and not impossible
        else "FAIL_P95"
        if impossible and complete
        else "FAIL_P95_EARLY"
        if impossible
        else "NOT_COMPLETED",
        "p95_is_full_sample": complete and requested >= SAMPLES,
    }


class ConfirmedDiagnosticFailure(Exception):
    pass


def record_call(result, root, route, budget, function, index, requested=SAMPLES):
    announce(event="operation_start", route=route, index=index, timeout_seconds=CALL_SECONDS)
    tick = time.perf_counter()
    value = function()
    elapsed = (time.perf_counter() - tick) * 1000
    raw = result["routes"].get(route, {}).get("raw_ms", []) + [elapsed]
    result["routes"][route] = distribution(raw, budget, requested)
    save(root / "result.json", result)
    announce(
        event="operation_done", route=route, index=index, ms=elapsed, status=result["routes"][route]["status"]
    )
    if (
        result.get("phase") == "baseline"
        and not result.get("preflight_only")
        and result["routes"][route]["status"] in {"FAIL_P95", "FAIL_P95_EARLY"}
    ):
        raise ConfirmedDiagnosticFailure(route)
    return value


def validate_list_page(page, all_ids, *, previous_ids=None, limit=5):
    """Fail closed on empty/truncated/repeated pages instead of claiming N/A."""
    previous = set() if previous_ids is None else set(previous_ids)
    values = [item["album_id"] for item in page["items"]]
    ids = set(values)
    expected_count = min(limit, len(all_ids) - len(previous))
    assert len(values) == len(ids) == expected_count and ids <= all_ids
    assert not (ids & previous)
    has_next = len(previous) + expected_count < len(all_ids)
    if has_next:
        assert isinstance(page["next_cursor"], str) and page["next_cursor"]
    else:
        assert page["next_cursor"] is None and (ids | previous) == all_ids
    return ids


def measure_case(root, case):
    seed = json.loads((root / "seed.json").read_text(encoding="utf-8"))
    marker = json.loads((root / "synthetic-scale-marker.json").read_text(encoding="utf-8"))
    preflight = marker.get("preflight_only", False)
    samples = 5 if preflight else SAMPLES
    result = {
        "case": case,
        "preflight_only": preflight,
        "phase": marker.get("phase", "baseline"),
        "configuration": MATRIX[case],
        "seed": {k: v for k, v in seed.items() if k != "albums"},
        "routes": {},
        "status": "RUNNING",
        "cold_read": {},
        "original_reads": 0,
        "asset_user_unchanged": False,
        "test_consumptions": None,
    }
    save(root / "result.json", result)
    c = build(settings(root))
    deny_originals(c)
    try:
        with TestClient(create_app(c, "scale-benchmark-only")) as api:
            api.headers["Authorization"] = "Bearer scale-benchmark-only"
            albums = seed["albums"]

            def get(path, **params):
                response = api.get(path, params=params)
                assert response.status_code == 200, response.text
                return response.json()

            def post(path, body):
                response = api.post(path, json=body, headers={"Idempotency-Key": uid()})
                assert response.status_code in (200, 202), response.text
                return response.json()

            announce(event="operation_start", route="cold_list", index=0, timeout_seconds=CALL_SECONDS)
            tick = time.perf_counter()
            first = get("/api/manual-albums", state="ACTIVE", limit=5)
            result["cold_read"] = {
                "route": "list_first",
                "ms": (time.perf_counter() - tick) * 1000,
                "definition": "first HTTP read in fresh measurement process after separate seed process; OS caches not flushed",
            }
            announce(event="operation_done", route="cold_list", index=0, ms=result["cold_read"]["ms"])
            list_cursor = first["next_cursor"]
            list_ids = {album["album_id"] for album in albums}
            first_ids = validate_list_page(first, list_ids)
            second_ids = None
            if list_cursor is not None:
                second = get("/api/manual-albums", state="ACTIVE", limit=5, cursor=list_cursor)
                second_ids = validate_list_page(second, list_ids, previous_ids=first_ids)
            page_cursors = {}
            for album in albums:
                value = get(
                    "/api/manual-albums/" + album["album_id"] + "/members", visibility="VISIBLE", limit=50
                )
                page_cursors[album["album_id"]] = value["next_cursor"]
            with c.store.read() as tx:
                initial_user = c.store.revision(tx, "asset_user")
            for route in ("list_first", "list_next", "detail", "members_first", "members_next"):
                if (route == "list_next" and list_cursor is None) or (
                    route == "members_next" and all(v is None for v in page_cursors.values())
                ):
                    result["routes"][route] = {
                        "status": "NOT_APPLICABLE",
                        "samples": 0,
                        "reason": "no second page at this fixture size",
                    }
                    continue
                for index in range(samples):
                    album = albums[index % len(albums)]
                    path = "/api/manual-albums/" + album["album_id"]

                    def read():
                        if route.startswith("list"):
                            value = get(
                                "/api/manual-albums",
                                state="ACTIVE",
                                limit=5,
                                **({"cursor": list_cursor} if route == "list_next" else {}),
                            )
                            actual_ids = validate_list_page(
                                value, list_ids, previous_ids=first_ids if route == "list_next" else None
                            )
                            assert actual_ids == (second_ids if route == "list_next" else first_ids)
                            return value
                        if route == "detail":
                            value = get(path)
                            assert (
                                value["member_count"] == MATRIX[case]["members_per_album"]
                                and value["visible_count"] == value["member_count"]
                            )
                            return value
                        value = get(
                            path + "/members",
                            visibility="VISIBLE",
                            limit=50,
                            **(
                                {"cursor": page_cursors[album["album_id"]]} if route == "members_next" else {}
                            ),
                        )
                        offset = 50 if route == "members_next" else 0
                        assert [i["asset_id"] for i in value["items"]] == album["order"][offset : offset + 50]
                        return value

                    record_call(result, root, route, READ_MS, read, index, requested=samples)
            for index in range(samples):
                album = albums[index % len(albums)]
                value = record_call(
                    result,
                    root,
                    "move",
                    CONTROL_MS,
                    lambda: post(
                        "/api/manual-albums/" + album["album_id"] + "/move-member",
                        {
                            "expected_revision": album["revision"],
                            "asset_id": album["order"][-1],
                            "before_asset_id": album["order"][0],
                        },
                    ),
                    index,
                    requested=samples,
                )
                album["revision"] = value["revision"]
                album["order"] = [album["order"][-1]] + album["order"][:-1]
            for index in range(samples):
                album = albums[index % len(albums)]
                announce(event="preparing_selection", timeout_seconds=CALL_SECONDS, index=index)
                selected = prepare(c, asset=album["order"][0])
                batch = record_call(
                    result,
                    root,
                    "accept",
                    CONTROL_MS,
                    lambda: post("/api/manual-member-batches", batch_body(album, selected)),
                    index,
                    requested=samples,
                )
                body = {
                    "expected_revision": batch["revision"],
                    "expected_attempt_id": batch["latest_attempt_id"],
                    "expected_album_revision": album["revision"],
                }
                final = record_call(
                    result,
                    root,
                    "cancel",
                    CONTROL_MS,
                    lambda: post("/api/manual-member-batches/" + batch["batch_id"] + "/cancel", body),
                    index,
                    requested=samples,
                )
                assert final["state"] == "CANCELLED" and final["counts"]["unprocessed"] == 1
            announce(event="operation_start", route="backup", timeout_seconds=BACKUP_SECONDS)
            tick = time.perf_counter()
            maintenance().backup(c.store, c.settings.data_dir, root / "backup")
            result["backup"] = {
                "samples": 1,
                "elapsed_ms": (time.perf_counter() - tick) * 1000,
                "diagnostic_budget_ms": BACKUP_SECONDS * 1000,
            }
            save(root / "result.json", result)
            announce(event="operation_done", route="backup", ms=result["backup"]["elapsed_ms"])
            announce(event="operation_start", route="restore", timeout_seconds=BACKUP_SECONDS)
            tick = time.perf_counter()
            maintenance().restore(root / "backup", root / "restored")
            result["restore"] = {
                "samples": 1,
                "elapsed_ms": (time.perf_counter() - tick) * 1000,
                "diagnostic_budget_ms": BACKUP_SECONDS * 1000,
            }
            announce(event="operation_done", route="restore", ms=result["restore"]["elapsed_ms"])
            announce(event="operation_start", route="restored_verification", timeout_seconds=BACKUP_SECONDS)
            restored = build(settings(root).model_copy(update={"data_dir": root / "restored"}))
            try:
                with restored.store.read() as tx:
                    for album in albums:
                        history = restored.manual_albums.records.history(tx, album["album_id"])
                        order = [
                            i["asset_id"]
                            for i in sorted(history["members"].values(), key=lambda i: i["ordinal"])
                        ]
                        assert order == album["order"]
                        assert history["album"]["revision"] == album["revision"]
            finally:
                restored.store.engine.dispose()
            with c.store.read() as tx:
                result["asset_user_unchanged"] = c.store.revision(tx, "asset_user") == initial_user
                result["test_consumptions"] = tx.connection.execute(
                    text("SELECT count(*) FROM retrieval_consumptions")
                ).scalar_one()
                result["actual_final_counts"] = {
                    t: tx.connection.execute(text("SELECT count(*) FROM " + t)).scalar_one()
                    for t in (
                        "manual_album_members",
                        "manual_album_events",
                        "manual_member_batches",
                        "operation_receipts",
                    )
                }
            assert result["asset_user_unchanged"] and result["test_consumptions"] == 0
            announce(event="operation_done", route="restored_verification")
            result["restore_order_and_revision_verified"] = True
            result["list_page_cardinality_cursor_disjoint_union_verified"] = True
            result["status"] = (
                "PREFLIGHT_COMPLETED"
                if preflight
                else "PASS"
                if all(r["status"] in {"PASS", "NOT_APPLICABLE"} for r in result["routes"].values())
                else "FAIL"
            )
    except ConfirmedDiagnosticFailure as exc:
        result["status"] = "FAIL_DIAGNOSTIC"
        result["stop_reason"] = "CONFIRMED_P95_FAILURE:" + str(exc)
        for route in (
            "list_first",
            "list_next",
            "detail",
            "members_first",
            "members_next",
            "move",
            "accept",
            "cancel",
        ):
            result["routes"].setdefault(
                route,
                {"status": "NOT_RUN_AFTER_CONFIRMED_FAILURE", "samples": 0, "requested_samples": SAMPLES},
            )
        for route in ("backup", "restore"):
            result[route] = {"status": "NOT_RUN_AFTER_CONFIRMED_FAILURE", "samples": 0}
    finally:
        c.store.engine.dispose()
        gc.collect()
        result["rss_end_after_gc_mib"] = psutil.Process().memory_info().rss / 1024**2
        save(root / "result.json", result)


def child(case, root, mode):
    root, marker = guarded_root(root)
    assert marker["case"] == case
    if mode == "seed":
        seed_case(root, case)
    else:
        measure_case(root, case)


def tree_rss_mib(process):
    """Windows venv redirectors run the interpreter in a child process."""
    total = 0
    for member in [process, *process.children(recursive=True)]:
        try:
            total += member.memory_info().rss
        except psutil.Error:
            pass
    return total / 1024**2


def stop_tree(process):
    try:
        members = [process, *process.children(recursive=True)]
    except psutil.Error:
        return
    for member in reversed(members):
        try:
            member.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(members, timeout=5)


def supervised(case, root, mode, *, case_budget_seconds=CASE_SECONDS):
    process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "scripts.benchmark_manual_scale",
            "--worker",
            mode,
            "--root",
            str(root),
            "--case",
            case,
        ],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    messages = queue.Queue()

    def read_output():
        for line in process.stdout:
            messages.put(line.rstrip())

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    monitor = psutil.Process(process.pid)
    started = time.monotonic()
    operation_deadline = started + (600 if mode == "seed" else CALL_SECONDS)
    memory = []
    reason = None
    logs = []
    try:
        while process.poll() is None:
            stamp = time.monotonic()
            try:
                rss = tree_rss_mib(monitor)
                memory.append({"elapsed_s": stamp - started, "rss_mib": rss})
                if rss > RSS_LIMIT_MIB:
                    reason = "RSS_LIMIT"
            except psutil.Error:
                pass
            while not messages.empty():
                line = messages.get()
                logs.append(line)
                try:
                    event = json.loads(line)
                    if event.get("event") in {"operation_start", "preparing_selection"}:
                        operation_deadline = stamp + event.get("timeout_seconds", CALL_SECONDS)
                    elif event.get("event") == "operation_done":
                        operation_deadline = stamp + CALL_SECONDS
                    if (
                        event.get("event") in {"seed_album_done", "seed_progress"}
                        or event.get("index", -1) % 20 == 19
                        or event.get("route") in {"backup", "restore"}
                    ):
                        announce(**({"case": case, "worker_mode": mode} | event))
                except ValueError:
                    pass
            if stamp - started > case_budget_seconds:
                reason = "CASE_TIME_LIMIT"
            elif stamp > operation_deadline:
                reason = "OPERATION_TIME_LIMIT"
            if reason:
                stop_tree(monitor)
                break
            time.sleep(0.05)
    finally:
        if process.poll() is None:
            stop_tree(monitor)
    process.wait()
    reader.join(timeout=1)
    while not messages.empty():
        logs.append(messages.get())
    (root / (mode + "-stdout.log")).write_text("\n".join(logs) + "\n", encoding="utf-8")
    result = {
        "mode": mode,
        "rss_scope": "sum of RSS for owned launcher and all interpreter descendants; not unique physical working set",
        "exit_code": process.returncode,
        "stop_reason": reason,
        "elapsed_seconds": time.monotonic() - started,
        "rss_samples": memory,
        "rss_begin_mib": memory[0]["rss_mib"] if memory else None,
        "rss_sampled_peak_mib": max((m["rss_mib"] for m in memory), default=None),
        "rss_last_sample_mib": memory[-1]["rss_mib"] if memory else None,
        "peak_sampling_interval_ms": 50,
        "stdout_path": str(root / (mode + "-stdout.log")),
    }
    save(root / (mode + "-resource.json"), result)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--case", choices=list(MATRIX), nargs="+", default=["L1", "L2", "L3", "M1", "M2", "M3"]
    )
    parser.add_argument("--phase", choices=["baseline", "final"], default="baseline")
    parser.add_argument("--output")
    parser.add_argument("--verify-seed", action="store_true")
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--worker", choices=["seed", "measure"], help=argparse.SUPPRESS)
    parser.add_argument("--root", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        child(args.case[0], args.root, args.worker)
        return
    cases = ["SMOKE"] if args.verify_seed else args.case
    output = Path(args.output or REPO / "docs" / "reports" / f"M1-B2-3-Scale-{args.phase}.json")
    report = {
        "phase": args.phase,
        "preflight_only": args.preflight,
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "synthetic_only": True,
        "harness_valid": True,
        "scope": "metadata-only manual albums; no original IO, image decoding, GPU/models, browser rendering, or whole-product capacity claim",
        "source_fingerprints": fingerprints(),
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip(),
        "machine": {
            "platform": platform.platform(),
            "python": sys.version,
            "logical_cpus": psutil.cpu_count(),
            "physical_memory_mib": psutil.virtual_memory().total / 1024**2,
        },
        "matrix": {k: MATRIX[k] for k in cases},
        "policy": {
            "samples_per_route": SAMPLES,
            "read_p95_ms": READ_MS,
            "control_p95_ms": CONTROL_MS,
            "single_request_limit_seconds": CALL_SECONDS,
            "single_backup_restore_limit_seconds": BACKUP_SECONDS,
            "single_case_wall_limit_seconds": CASE_SECONDS,
            "rss_limit_mib": RSS_LIMIT_MIB,
            "fail_early": "baseline: six over-budget calls prove p95 failure; stop the case and mark remaining routes NOT_RUN_AFTER_CONFIRMED_FAILURE. final: all applicable routes run 100 samples unless a hard watchdog limit intervenes.",
            "cold_read": "new measurement process after seed process exits; not OS-cache cold",
        },
        "cases": [],
    }
    for case in cases:
        root = Path(tempfile.mkdtemp(prefix="pvi-manual-scale-"))
        save(
            root / "synthetic-scale-marker.json",
            {"synthetic_only": True, "case": case, "preflight_only": args.preflight, "phase": args.phase},
        )
        case_started = time.monotonic()
        record = {"case": case, "temporary_root": str(root), "status": "NOT_COMPLETED"}
        report["cases"].append(record)
        save(output, report)
        announce(event="case_start", case=case, phase=args.phase)
        record["seed_process"] = supervised(case, root, "seed")
        if record["seed_process"]["exit_code"] == 0:
            record["seed"] = json.loads((root / "seed.json").read_text(encoding="utf-8"))
            record["seed"].pop("albums", None)
            if args.verify_seed:
                record["status"] = "SEED_VALIDATED_ONLY"
            else:
                record["measurement_process"] = supervised(
                    case,
                    root,
                    "measure",
                    case_budget_seconds=max(0, CASE_SECONDS - (time.monotonic() - case_started)),
                )
                if (root / "result.json").exists():
                    record["measurement"] = json.loads((root / "result.json").read_text(encoding="utf-8"))
                if record["measurement_process"]["exit_code"] == 0:
                    record["status"] = record["measurement"]["status"]
                else:
                    record["stop_reason"] = record["measurement_process"]["stop_reason"] or "CHILD_ERROR"
        else:
            record["stop_reason"] = record["seed_process"]["stop_reason"] or "SEED_ERROR"
        report["source_unchanged"] = report["source_fingerprints"] == fingerprints()
        report["passed"] = (
            not args.verify_seed
            and not args.preflight
            and report["source_unchanged"]
            and all(r["status"] == "PASS" for r in report["cases"])
            and len(report["cases"]) == len(cases)
        )
        save(output, report)
        announce(event="case_done", case=case, status=record["status"], output=str(output))


if __name__ == "__main__":
    main()
