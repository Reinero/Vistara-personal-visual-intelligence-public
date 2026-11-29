"""Compare SQLite checkpoint layouts and crash-test a split append in a disposable v11 archive copy."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from pvi_core.platform.adapters.database import Database
from pvi_core.platform.adapters.maintenance import backup, restore

PARTS_SCHEMA = """CREATE TABLE checkpoint_probe_parts(
    build_id TEXT NOT NULL REFERENCES tag_source_builds(build_id),
    ordinal INTEGER NOT NULL CHECK(ordinal>=0),
    chunk_id TEXT NOT NULL REFERENCES tag_source_chunks(chunk_id),
    PRIMARY KEY(build_id,ordinal)) WITHOUT ROWID"""


def connect(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    return db


def frozen(db):
    build, header, chunks = db.execute("""
        SELECT build_id,input_json,chunks_json FROM tag_source_builds
        WHERE state='SUCCEEDED' ORDER BY length(input_json) DESC LIMIT 1
    """).fetchone()
    return build, hashlib.sha256(header.encode()).hexdigest(), json.loads(chunks)


def append(db, build, ordinal, chunk):
    previous = db.execute(
        "SELECT max(ordinal) FROM checkpoint_probe_parts WHERE build_id=?", (build,)
    ).fetchone()[0]
    existing = db.execute(
        "SELECT chunk_id FROM checkpoint_probe_parts WHERE build_id=? AND ordinal=?", (build, ordinal)
    ).fetchone()
    if existing:
        if existing[0] != chunk:
            raise ValueError("conflicting replay")
        return
    if ordinal != (0 if previous is None else previous + 1):
        raise ValueError("non-contiguous checkpoint")
    db.execute("INSERT INTO checkpoint_probe_parts VALUES(?,?,?)", (build, ordinal, chunk))


def progress(db, build):
    records = list(
        db.execute(
            "SELECT ordinal,chunk_id FROM checkpoint_probe_parts WHERE build_id=? ORDER BY ordinal", (build,)
        )
    )
    if any(ordinal != expected for expected, (ordinal, _) in enumerate(records)):
        raise ValueError("checkpoint contains a gap")
    return records


def child(path, mode):
    db = connect(path)
    build, _, chunks = frozen(db)
    ordinal = len(chunks) - 2
    db.execute("BEGIN IMMEDIATE")
    append(db, build, ordinal, chunks[ordinal])
    if mode == "after_commit":
        db.commit()
    os._exit(71)  # Deliberately omit normal connection and WAL cleanup.


def run(source, target):
    target.mkdir()
    library = target / "library"
    shutil.copytree(source, library)
    if (library / "runtime/session.json").exists():
        raise ValueError("expected a stopped, restored archive")
    path = library / "db/pvi.sqlite3"
    wal = path.with_name(path.name + "-wal")
    with closing(connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        assert db.execute("SELECT count(*) FROM assets WHERE retired_at IS NULL").fetchone()[0] == 10600
        build, digest, chunks = frozen(db)
        original = db.execute(
            "SELECT chunks_json FROM tag_source_builds WHERE build_id=?", (build,)
        ).fetchone()[0]
        header_bytes = db.execute(
            "SELECT length(CAST(input_json AS BLOB)) FROM tag_source_builds WHERE build_id=?", (build,)
        ).fetchone()[0]
        assert len(chunks) >= 5
        db.execute(PARTS_SCHEMA)
        db.execute("CREATE TABLE checkpoint_probe_lists(build_id TEXT PRIMARY KEY,chunks_json TEXT NOT NULL)")
        end = len(chunks) - 3
        prefix = json.dumps(chunks[:end], separators=(",", ":"))
        db.execute("UPDATE tag_source_builds SET chunks_json=? WHERE build_id=?", (prefix, build))
        db.execute("INSERT INTO checkpoint_probe_lists VALUES(?,?)", (build, prefix))
        db.executemany(
            "INSERT INTO checkpoint_probe_parts VALUES(?,?,?)",
            ((build, i, chunk) for i, chunk in enumerate(chunks[:end])),
        )
        db.commit()
        samples = {}
        for layout in ("original", "split_list", "split_rows"):
            series = []
            for ordinal in range(end, len(chunks)):
                assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
                db.execute("BEGIN IMMEDIATE")
                if layout == "split_rows":
                    append(db, build, ordinal, chunks[ordinal])
                else:
                    table = "tag_source_builds" if layout == "original" else "checkpoint_probe_lists"
                    value = json.dumps(chunks[: ordinal + 1], separators=(",", ":"))
                    db.execute(f"UPDATE {table} SET chunks_json=? WHERE build_id=?", (value, build))
                db.commit()
                series.append(wal.stat().st_size)
            samples[layout] = series
        print("WAL bytes", samples, flush=True)
        db.execute("UPDATE tag_source_builds SET chunks_json=? WHERE build_id=?", (original, build))
        db.execute("DROP TABLE checkpoint_probe_lists")
        db.execute("DELETE FROM checkpoint_probe_parts WHERE ordinal>=?", (end + 1,))
        db.commit()

    proofs = {}
    for mode, expected in (("before_commit", end + 1), ("after_commit", end + 2)):
        rc = subprocess.run(
            [sys.executable, "-m", "scripts.probe_source_checkpoint_split", "--child", mode, str(path)],
            check=False,
        ).returncode
        assert rc == 71
        with closing(connect(path)) as db:
            assert progress(db, build) == list(enumerate(chunks[:expected]))
            assert frozen(db)[1] == digest
        proofs[mode] = expected
        print(mode, "retained", expected, "chunks", flush=True)

    store = Database(library)
    start = time.monotonic()
    try:
        backup(store, library, target / "backup")
    finally:
        store.engine.dispose()
    backup_seconds = time.monotonic() - start
    manifest = json.loads((target / "backup/manifest.json").read_text(encoding="utf8"))
    start = time.monotonic()
    restored = restore(target / "backup", target / "restored")
    restore_seconds = time.monotonic() - start
    tracks = []
    for file in (path, target / "restored/db/pvi.sqlite3"):
        with closing(connect(file)) as db:
            assert frozen(db) == (build, digest, chunks)
            assert progress(db, build) == list(enumerate(chunks[:-1]))
            append(db, build, len(chunks) - 2, chunks[-2])  # Redelivery after lost acknowledgment.
            append(db, build, len(chunks) - 1, chunks[-1])
            db.commit()
            assert progress(db, build) == list(enumerate(chunks))
            assert not db.execute("PRAGMA foreign_key_check").fetchone()
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            tracks.append(len(progress(db, build)))
            try:
                append(db, build, 0, chunks[-1])
            except ValueError as error:
                assert str(error) == "conflicting replay"
            else:
                raise AssertionError("conflicting replay accepted")
            db.execute("DELETE FROM checkpoint_probe_parts WHERE build_id=? AND ordinal=1", (build,))
            try:
                progress(db, build)
            except ValueError as error:
                assert str(error) == "checkpoint contains a gap"
            else:
                raise AssertionError("checkpoint gap accepted")
            db.rollback()
    out = dict(
        assets=10600,
        chunks=len(chunks),
        header_bytes=header_bytes,
        wal_bytes=samples,
        committed_prefix=proofs,
        resumed_counts=tracks,
        header_sha256=digest,
        backup_version=manifest["format_version"],
        files=restored["file_count"],
        conflicting_replay_rejected=True,
        gap_rejected=True,
        backup_seconds=backup_seconds,
        restore_seconds=restore_seconds,
    )
    (target / "result.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf8")
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path, nargs="?")
    parser.add_argument("--child", choices=("before_commit", "after_commit"))
    options = parser.parse_args()
    if options.child:
        child(options.source, options.child)
    elif options.target:
        run(options.source, options.target)
    else:
        parser.error("a new target directory is required")
