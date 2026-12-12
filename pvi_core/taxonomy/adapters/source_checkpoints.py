"""Ordered, transaction-local progress for an unfinished source publication."""

import hashlib
import json

from pvi_core.kernel.tag_types import require

REVISION = "0037_source_build_checkpoints"
MARK = '{"storage":"source-checkpoint-rows-v1"}'
EMPTY = hashlib.sha256(b"").hexdigest()


def digest(previous, chunk):
    require(
        isinstance(chunk, str) and len(chunk) == 64 and all(c in "0123456789abcdef" for c in chunk),
        "TAG_ARTIFACT_INVALID",
    )
    return hashlib.sha256(bytes.fromhex(previous) + bytes.fromhex(chunk)).hexdigest()


def validate_layout(db):
    invalid = db.execute(
        """
        SELECT 1 FROM tag_source_builds b LEFT JOIN tag_source_progress h USING(build_id)
        WHERE (b.chunks_json=? AND (h.build_id IS NULL OR b.state IN ('SUCCEEDED','RETIRED')))
           OR (b.chunks_json!=? AND h.build_id IS NOT NULL)
        LIMIT 1
    """,
        (MARK, MARK),
    ).fetchone()
    require(invalid is None, "TAG_ARTIFACT_INVALID")
    for table in ("tag_source_progress", "tag_source_progress_parts"):
        require(not db.execute(f"PRAGMA foreign_key_check({table})").fetchone(), "TAG_ARTIFACT_INVALID")


def chunks(db, build, raw):
    if raw != MARK:
        items = json.loads(raw)
        require(
            isinstance(items, list) and all(isinstance(cid, str) and len(cid) == 64 for cid in items),
            "TAG_ARTIFACT_INVALID",
        )
        return items
    head = db.execute("SELECT count,digest FROM tag_source_progress WHERE build_id=?", (build,)).fetchone()
    require(head is not None, "TAG_ARTIFACT_INVALID")
    items = []
    stamp = EMPTY
    for ordinal, cid in db.execute(
        "SELECT ordinal,chunk_id FROM tag_source_progress_parts WHERE build_id=? ORDER BY ordinal", (build,)
    ):
        require(ordinal == len(items), "TAG_ARTIFACT_INVALID")
        stamp = digest(stamp, cid)
        items.append(cid)
    require((len(items), stamp) == tuple(head), "TAG_ARTIFACT_INVALID")
    return items


def append_batch(db, build, items, start):
    """Append a bounded suffix under one transaction without copying every previous prefix."""
    require(0 <= start < len(items), "TAG_ARTIFACT_INVALID")
    head = db.execute("SELECT count,digest FROM tag_source_progress WHERE build_id=?", (build,)).fetchone()
    if head is None:
        # First append converts an older inline checkpoint to row storage.
        append(db, build, items[:start + 1])
        start += 1
        if start == len(items):
            return
        head = db.execute("SELECT count,digest FROM tag_source_progress WHERE build_id=?", (build,)).fetchone()
    require(head[0] == start, "TAG_ARTIFACT_INVALID")
    stamp = head[1]
    for i in range(start, len(items)):
        stamp = digest(stamp, items[i])
    db.executemany(
        "INSERT INTO tag_source_progress_parts VALUES (?,?,?)",
        ((build, i, items[i]) for i in range(start, len(items))),
    )
    db.execute("UPDATE tag_source_progress SET count=?,digest=? WHERE build_id=?", (len(items), stamp, build))


def append(db, build, items):
    ordinal, cid = len(items) - 1, items[-1]
    head = db.execute("SELECT count,digest FROM tag_source_progress WHERE build_id=?", (build,)).fetchone()
    if head is None:
        raw = db.execute("SELECT chunks_json FROM tag_source_builds WHERE build_id=?", (build,)).fetchone()[0]
        require(raw != MARK and json.loads(raw) == items[:-1], "TAG_ARTIFACT_INVALID")
        stamp = EMPTY
        for old in items[:-1]:
            stamp = digest(stamp, old)
        db.execute("INSERT INTO tag_source_progress VALUES(?,?,?)", (build, ordinal, stamp))
        db.executemany(
            "INSERT INTO tag_source_progress_parts VALUES(?,?,?)",
            ((build, n, old) for n, old in enumerate(items[:-1])),
        )
        db.execute("UPDATE tag_source_builds SET chunks_json=? WHERE build_id=?", (MARK, build))
        head = (ordinal, stamp)
    if head[0] == ordinal + 1:
        existing = db.execute(
            "SELECT chunk_id FROM tag_source_progress_parts WHERE build_id=? AND ordinal=?", (build, ordinal)
        ).fetchone()
        require(existing is not None and existing[0] == cid, "TAG_ARTIFACT_INVALID")
        return
    require(head[0] == ordinal, "TAG_ARTIFACT_INVALID")
    db.execute("INSERT INTO tag_source_progress_parts VALUES (?,?,?)", (build, ordinal, cid))
    db.execute(
        "UPDATE tag_source_progress SET count=?,digest=? WHERE build_id=?",
        (len(items), digest(head[1], cid), build),
    )
