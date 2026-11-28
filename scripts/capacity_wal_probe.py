"""Sample PASSIVE checkpoint frames for a running isolated capacity benchmark."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep


def sample(database, wal):
    before = monotonic()
    try:
        allocated = wal.stat().st_size
    except FileNotFoundError:
        allocated = 0
    status = {"monotonic_seconds": before, "wal_file_bytes": allocated}
    if not allocated:
        return status
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0)) as connection:
            busy, total, copied = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        return {
            **status, "busy": busy, "log_frames": total, "checkpointed_frames": copied,
            "checkpoint_seconds": monotonic() - before,
        }
    except (OSError, sqlite3.Error) as exc:
        return {**status, "error": getattr(exc, "sqlite_errorname", type(exc).__name__)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="SQLite database in the isolated benchmark directory")
    parser.add_argument("until", type=Path, help="Monitor environment.json written on child exit")
    parser.add_argument("output", type=Path)
    parser.add_argument("--timeout-seconds", type=int, default=7200)
    args = parser.parse_args()
    if args.until.exists() or args.timeout_seconds <= 0:
        parser.error("Require an unfinished benchmark and a positive timeout")
    database = args.database.resolve()
    wal = database.with_name(database.name + "-wal")
    deadline = monotonic() + args.timeout_seconds
    with args.output.open("x", encoding="utf8") as out:
        while monotonic() < deadline:
            done = args.until.is_file()
            print(json.dumps(sample(database, wal)), file=out, flush=True)
            if done:
                return 0
            sleep(1)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
