"""Isolated SQLite catalog/WAL microbenchmark; no access to the PVI library."""

import argparse
import hashlib
import json
import math
import platform
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

import psutil


def connection(path):
    return closing(sqlite3.connect(path, isolation_level=None, timeout=5))


def quantiles(samples):
    ordered = sorted(samples)
    return {f"p{p}": ordered[math.ceil(len(ordered) * p / 100) - 1] for p in (50, 95, 99)}


def disk_bytes(folder):
    return sum(p.stat().st_size for p in folder.glob("catalog.db*") if p.exists())


def gpu_sample():
    try:
        return subprocess.check_output(
            ["nvidia-smi", "--query-gpu=uuid,memory.used,memory.total", "--format=csv,noheader,nounits"],
            timeout=3,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def run(folder, count, rounds):
    folder.mkdir(parents=True, exist_ok=False)
    db = folder / "catalog.db"
    sql = "SELECT id FROM asset WHERE (sort_key,id) < (?,?) ORDER BY sort_key DESC,id DESC LIMIT 42"
    process = psutil.Process()
    baseline_gpu = gpu_sample()
    baseline_cpu = process.cpu_times()
    start = time.perf_counter()
    stop = Event()
    samples = []

    def sample():
        process.cpu_percent()
        while True:
            samples.append(
                [
                    time.perf_counter() - start,
                    process.memory_info().rss,
                    process.cpu_percent(),
                    disk_bytes(folder),
                ]
            )
            if stop.wait(0.1):
                return

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(sample)
        try:
            with connection(db) as w, connection(db) as r:
                w.execute("PRAGMA journal_mode=WAL")
                w.execute("CREATE TABLE asset(id INTEGER PRIMARY KEY, sort_key INTEGER NOT NULL)")
                w.execute("CREATE INDEX asset_order ON asset(sort_key DESC,id DESC)")
                build_start = time.perf_counter()
                for lo in range(1, count + 1, 1000):
                    w.execute("BEGIN IMMEDIATE")
                    w.executemany(
                        "INSERT INTO asset VALUES (?,?)",
                        ((i, i // 3) for i in range(lo, min(count + 1, lo + 1000))),
                    )
                    w.commit()
                build_seconds = time.perf_counter() - build_start
                w.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                explain = w.execute("EXPLAIN QUERY PLAN " + sql, (count // 3, count)).fetchall()
                r.execute("BEGIN")
                assert r.execute("SELECT count(*) FROM asset").fetchone()[0] == count
                latencies = []
                writes = []
                counts = []
                ids_hash = hashlib.sha256()
                for i in range(rounds):
                    # Walk deterministic anchors across the ordinal space, including tied sort keys.
                    anchor = 43 + (i * 7919) % (count - 42)
                    t = time.perf_counter()
                    page = [row[0] for row in r.execute(sql, (anchor // 3, anchor))]
                    latencies.append((time.perf_counter() - t) * 1000)
                    assert page == list(range(anchor - 1, anchor - 43, -1))
                    ids_hash.update(json.dumps(page).encode())
                    t = time.perf_counter()
                    ident = count + i + 1
                    w.execute("INSERT INTO asset VALUES (?,?)", (ident, ident // 3))
                    writes.append((time.perf_counter() - t) * 1000)
                    if i in (0, rounds - 1):
                        counts.append(w.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())
                assert r.execute("SELECT count(*) FROM asset").fetchone()[0] == count
                pinned_disk = disk_bytes(folder)
                r.commit()
                released = w.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                assert r.execute("SELECT count(*) FROM asset").fetchone()[0] == count + rounds
        finally:
            stop.set()
            future.result()
    end_cpu = process.cpu_times()
    return dict(
        kind="synthetic_metadata_sqlite_microbench",
        python=sys.version,
        os=platform.platform(),
        sqlite=sqlite3.sqlite_version,
        ram_bytes=psutil.virtual_memory().total,
        assets=count,
        rounds=rounds,
        elapsed_seconds=time.perf_counter() - start,
        build_seconds=build_seconds,
        plan=explain,
        query_ms=latencies,
        query_percentiles_ms=quantiles(latencies),
        write_ms=writes,
        write_percentiles_ms=quantiles(writes),
        result_digest=ids_hash.hexdigest(),
        passive_while_pinned=counts,
        passive_after_release=released,
        pinned_disk_bytes=pinned_disk,
        rss_sampled_peak=max(x[1] for x in samples),
        disk_peak_bytes=max(pinned_disk, max(x[3] for x in samples)),
        cpu_seconds=end_cpu.user + end_cpu.system - baseline_cpu.user - baseline_cpu.system,
        sample_columns=["seconds", "rss_bytes", "process_cpu_percent", "db_wal_shm_bytes"],
        samples=samples,
        gpu_baseline=baseline_gpu,
        gpu_end=gpu_sample(),
        gpu_workload="CPU-only SQL; process GPU allocation N/A; endpoint readings are not peaks",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new isolated output directory")
    parser.add_argument("--assets", type=int, default=100_000)
    parser.add_argument("--rounds", type=int, default=200)
    args = parser.parse_args()
    if args.assets < 43 or args.rounds < 1:
        parser.error("assets >= 43 and rounds >= 1 required")
    result = run(args.output, args.assets, args.rounds)
    (args.output / "result.json").write_text(json.dumps(result, indent=2), encoding="utf8")
    print(
        json.dumps(
            {
                k: result[k]
                for k in (
                    "assets",
                    "build_seconds",
                    "query_percentiles_ms",
                    "write_percentiles_ms",
                    "passive_after_release",
                )
            }
        )
    )
