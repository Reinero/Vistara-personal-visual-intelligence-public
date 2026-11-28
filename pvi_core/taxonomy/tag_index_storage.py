"""Versioned compact read masks for an authenticated published source generation."""

import json
import re
import sqlite3
import sys
from array import array
from contextlib import closing

from pvi_core.kernel.tag_types import canonical, require
from pvi_core.taxonomy.candidate_counts import CandidateCounts
from pvi_core.taxonomy.compact_masks import CompactMasks

ROOT = "indexes/source-postings"
POSTINGS_FILE = re.compile(r"indexes/source-postings/[a-f0-9-]{36}\.sqlite3")
MASK_FIELDS = ("raw", "concept", "suppressed", "conflicts_raw", "conflicts_concept")
COVERAGE_FIELDS = ("ready", "failed", "unsupported")


def reference(projection_id, attachment):
    if attachment is None:
        return None
    require(isinstance(attachment, dict) and set(attachment) == {"sha256"}, "TAG_ARTIFACT_INVALID")
    ref = f"{ROOT}/{projection_id}.sqlite3"
    digest = attachment["sha256"]
    require(POSTINGS_FILE.fullmatch(ref) and isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest),
            "TAG_ARTIFACT_INVALID")
    return ref, digest


def _masks(index):
    yield ["confirmed"], index.base.facts.entries
    for sid, source in zip(index.view["source_views"], index.base.sources, strict=True):
        for field in MASK_FIELDS:
            yield ["source", sid, field], source[field].entries
        yield ["coverage", sid], {field: source[field] for field in COVERAGE_FIELDS}
    for tag, masks in index.observed.items():
        yield ["observed", *tag], masks.entries


def _encode(index):
    for family, masks in _masks(index):
        lane = canonical(family)
        for key, value in masks.items():
            if isinstance(value, int):
                yield lane, key, "bits", value.to_bytes((value.bit_length() + 7) // 8, "little")
            else:
                values = value
                if sys.byteorder != "little":
                    values = array("I", value)
                    values.byteswap()
                yield lane, key, "positions", values.tobytes()


def write_postings(path, projection_id, index):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA user_version=1")
        db.execute("CREATE TABLE generation(projection_id TEXT NOT NULL, size INTEGER NOT NULL)")
        db.execute("INSERT INTO generation VALUES (?,?)", (projection_id, index.base.total))
        db.execute("CREATE TABLE positions(ordinal INTEGER PRIMARY KEY,asset_id TEXT NOT NULL)")
        db.executemany("INSERT INTO positions VALUES (?,?)", ((i, a) for a, i in index.positions.items()))
        db.execute("CREATE TABLE masks(lane TEXT NOT NULL, key TEXT NOT NULL, encoding TEXT NOT NULL, data BLOB NOT NULL,"
                   "PRIMARY KEY(lane,key)) WITHOUT ROWID")
        db.executemany("INSERT INTO masks VALUES (?,?,?,?)", _encode(index))


def _decode(encoding, payload, count):
    require(isinstance(payload, bytes), "TAG_ARTIFACT_INVALID")
    if encoding == "bits":
        require(len(payload) <= (count + 7) // 8, "TAG_ARTIFACT_INVALID")
        bits = int.from_bytes(payload, "little")
        require(bits.bit_length() <= count, "TAG_ARTIFACT_INVALID")
        return bits
    require(encoding == "positions" and len(payload) % 4 == 0 and 0 < len(payload) <= 4 * count,
            "TAG_ARTIFACT_INVALID")
    positions = array("I")
    positions.frombytes(payload)
    if sys.byteorder != "little":
        positions.byteswap()
    require(positions[-1] < count, "TAG_ARTIFACT_INVALID")
    return positions


def read_postings(path, projection_id, view, count):
    base = CandidateCounts.from_batches(view, 0, ())
    base.total = count
    base.universe = (1 << count) - 1
    sources = dict(zip(view["source_views"], base.sources, strict=True))
    observed = {}
    positions = {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        require(db.execute("PRAGMA user_version").fetchone() == (1,), "TAG_ARTIFACT_INVALID")
        require(db.execute("SELECT projection_id,size FROM generation").fetchall() == [(projection_id, count)],
                "TAG_ARTIFACT_INVALID")
        for ordinal, asset in db.execute("SELECT ordinal,asset_id FROM positions ORDER BY ordinal"):
            require(ordinal == len(positions) and asset not in positions, "TAG_ARTIFACT_INVALID")
            positions[asset] = ordinal
        require(len(positions) == count, "TAG_ARTIFACT_INVALID")
        for lane, key, encoding, payload in db.execute("SELECT lane,key,encoding,data FROM masks"):
            family, *parts = json.loads(lane)
            value = _decode(encoding, payload, count)
            if family == "confirmed":
                base.facts.entries[key] = value
            elif family == "source":
                sid, field = parts
                require(field in MASK_FIELDS, "TAG_ARTIFACT_INVALID")
                sources[sid][field].entries[key] = value
            elif family == "coverage":
                (sid,) = parts
                require(key in COVERAGE_FIELDS and isinstance(value, int), "TAG_ARTIFACT_INVALID")
                sources[sid][key] = value
            else:
                require(family == "observed" and len(parts) == 3 and key in sources, "TAG_ARTIFACT_INVALID")
                tag = tuple(parts)
                if tag not in observed:
                    observed[tag] = CompactMasks()
                observed[tag].entries[key] = value
    return positions, base, observed
