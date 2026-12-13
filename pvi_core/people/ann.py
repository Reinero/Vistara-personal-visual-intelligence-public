"""Immutable CPU candidate index with a bounded, authoritative observation delta."""

import json
import os
import re
import shutil
import sqlite3
import struct
import tempfile
from contextlib import closing
from hashlib import sha256
from itertools import chain, islice
from pathlib import Path
from threading import Lock
from uuid import uuid4

import psutil
from sqlalchemy import bindparam, text

from pvi_core.kernel.tag_types import canonical, require
from pvi_core.kernel.types import PVIError
from pvi_core.people.capacity import DISK_RESERVE, GIB, RAM_RESERVE, VECTOR_BYTES
from pvi_core.people.catalog import VISIBLE_FILE_ROWS
from pvi_core.people.vector_segments import file_digest
from pvi_core.platform.file_safety import directory_guard, has_link

ROOT = "indexes/people-ann"
POINTER = "people_ann_active"
MEMBERS = "members.sqlite3"
INDEX = "index.faiss"
FILES = {MEMBERS, INDEX}
SHARD_ROWS = 125_000
RECIPE = "ccip-fp32-ip-v1"
DIM = VECTOR_BYTES // 4
MAX_DELTA = 4096
MAX_CANDIDATES = 4096
IVF_PROBES = 192
MAPPED_IVF_PROBES = 256
THRESHOLD = 0.06254200637340546
ARTIFACT = re.compile(
    r"indexes/people-ann/[a-f0-9]{32}/(?:members\.sqlite3|index(?:-\d{4})?\.faiss|index-\d{4}\.ivf)"
)
IVF_HEADER = struct.Struct("<8sIIQ")
IVF_MAGIC = b"PVIIVF1\0"
ELIGIBLE = (
    " EXISTS(SELECT 1 " + VISIBLE_FILE_ROWS + " AND f.asset_id=p.asset_id AND l.retired_at IS NULL)"
    " AND EXISTS(SELECT 1 FROM assets a WHERE a.asset_id=p.asset_id AND a.retired_at IS NULL)"
)


def parse_pointer(raw):
    value = json.loads(raw)
    required = {"generation", "recipe", "count", "watermark", "files"}
    require(
        isinstance(value, dict)
        and set(value) in (required, required | {"segments"})
        and isinstance(value["generation"], str)
        and bool(re.fullmatch(r"[a-f0-9]{32}", value["generation"]))
        and value["recipe"] == RECIPE
        and type(value["count"]) is int
        and 0 < value["count"] <= 10_000_000
        and type(value["watermark"]) is int
        and value["watermark"] >= 0
        and isinstance(value["files"], dict)
        and all(
            isinstance(v, str) and bool(re.fullmatch(r"[a-f0-9]{64}", v)) for v in value["files"].values()
        ),
        "PEOPLE_INDEX_INVALID",
    )
    segments = value.get("segments")
    if "segments" not in value:
        require(set(value["files"]) == FILES, "PEOPLE_INDEX_INVALID")
    else:
        require(
            isinstance(segments, list)
            and 2 <= len(segments) <= 100
            and all(
                isinstance(segment, dict)
                and set(segment) == {"name", "count"}
                and segment["name"] in (f"index-{i:04d}.faiss", f"index-{i:04d}.ivf")
                and type(segment["count"]) is int
                and segment["count"] > 0
                for i, segment in enumerate(segments)
            )
            and sum(segment["count"] for segment in segments) == value["count"]
            and set(value["files"]) == {MEMBERS, *(segment["name"] for segment in segments)},
            "PEOPLE_INDEX_INVALID",
        )
    return value


def artifact_paths(raw):
    pointer = parse_pointer(raw)
    return {f"{ROOT}/{pointer['generation']}/{name}": sha for name, sha in pointer["files"].items()}


def active_pointer(tx):
    raw = tx.connection.execute(text("SELECT value FROM app_state WHERE name='people_ann_active'")).scalar()
    if raw is not None:
        try:
            return parse_pointer(raw)
        except (TypeError, ValueError) as exc:
            raise PVIError("PEOPLE_INDEX_INVALID", "候选索引无法读取，请重建。", 409) from exc
    return None


def delta_watermark(tx, pointer, additional=0):
    watermark = tx.connection.execute(
        text("SELECT COALESCE(max(seq),0) FROM people_face_changes")
    ).scalar_one()
    require(watermark >= pointer["watermark"], "PEOPLE_INDEX_INVALID")
    require(
        watermark - pointer["watermark"] + additional <= MAX_DELTA,
        "PEOPLE_ANN_REBUILD_REQUIRED",
        "新增观测超过增量检索预算，请重建索引。",
    )
    return watermark


def _dependencies():
    try:
        import faiss
        import numpy as np
    except ImportError as exc:
        raise PVIError("PEOPLE_ANN_UNAVAILABLE", "请安装 people-ann 运行依赖。", 503) from exc
    faiss.omp_set_num_threads(4)
    return faiss, np


def _units(np, features):
    values = np.frombuffer(b"".join(features), dtype="<f4").reshape(-1, DIM)
    norms = np.linalg.norm(values, axis=1)
    require(bool(np.all(np.isfinite(norms) & (norms > 0))), "PEOPLE_FEATURE_INVALID")
    return np.ascontiguousarray(values / norms[:, None])


def _distance(np, left, right):
    return np.clip(
        (29.18642234802246 - (left * 29.186418533325195) @ right.T) / 58.37284469604492,
        0,
        1,
    )


def _read_budget(bytes_needed, *, building=False):
    hard = (16 if building else 12) * GIB
    if bytes_needed > min(hard, psutil.virtual_memory().available - RAM_RESERVE):
        raise PVIError("PEOPLE_ANN_CAPACITY_EXCEEDED", "人物候选索引超出当前内存预算。", 409)


def stage_candidates(store, data_dir, additions=(), *, stop=lambda: False):
    """Build immutable files; the caller owns the final pointer transaction."""
    faiss, np = _dependencies()
    generation = uuid4().hex
    root = data_dir / ROOT
    staging = data_dir / "staging"
    if has_link(root) or has_link(staging):
        raise PVIError("INVALID_ARTIFACT_PATH", "候选索引目录不能包含链接。", 409)
    root.mkdir(parents=True, exist_ok=True)
    staging.mkdir(exist_ok=True)
    with directory_guard(root), directory_guard(staging), tempfile.TemporaryDirectory(dir=staging) as work:
        staged = Path(work) / generation
        staged.mkdir()
        with store.read() as tx:
            pointer = _build_snapshot(tx, staged, generation, faiss, np, additions, stop)
        require(not stop(), "TASK_CANCELLED")
        staged.replace(root / generation)
        PeopleCandidates(data_dir)._open(pointer, faiss, np)
    return pointer


def publish_candidates(tx, pointer):
    tx.connection.execute(text(
        "INSERT INTO app_state(name,value) VALUES('people_ann_active',:value) "
        "ON CONFLICT(name) DO UPDATE SET value=excluded.value"
    ), {"value": canonical(pointer)})


def build_candidates(store, data_dir):
    pointer = stage_candidates(store, data_dir)
    with store.write() as tx:
        require(tx.connection.exec_driver_sql("SELECT coalesce(max(seq),0) FROM people_face_changes").scalar_one()
                == pointer["watermark"], "GENERATION_CHANGED")
        publish_candidates(tx, pointer)
    return pointer


def _build_snapshot(tx, staged, generation, faiss, np, additions=(), stopping=lambda: False):
    sql = tx.connection
    count, first, last = sql.execute(
        text("SELECT count(*),min(position),max(position) FROM people_faces")
    ).one()
    count += len(additions)
    require(0 < count <= 10_000_000, "PEOPLE_INDEX_INVALID", "人物观测数量超出索引格式范围。")
    watermark = sql.execute(text("SELECT COALESCE(max(seq),0) FROM people_face_changes")).scalar_one()
    _read_budget(2 * min(count, SHARD_ROWS) * (VECTOR_BYTES + 8) + 600 * 1024**2, building=True)
    require(
        shutil.disk_usage(staged).free > DISK_RESERVE + count * (VECTOR_BYTES + 256),
        "PEOPLE_ANN_CAPACITY_EXCEEDED",
        "候选索引磁盘余量不足。",
    )
    if count < 4096 or additions:
        index = faiss.IndexFlatIP(DIM)
    else:
        nlist = min(256, count // 64)
        index = faiss.IndexIVFFlat(faiss.IndexFlatIP(DIM), DIM, nlist, faiss.METRIC_INNER_PRODUCT)
        sample_positions = np.random.default_rng(20261126).choice(count, min(count, 20_000), replace=False)
        query = text("SELECT feature FROM people_faces WHERE position IN :positions ORDER BY position")
        query = query.bindparams(bindparam("positions", expanding=True))
        positions = sorted(sample_positions.tolist())
        if first != 0 or last != count - 1:
            # Training samples are drawn by rank even when retired observations left holes.
            ranks = set(positions)
            positions = [
                position
                for rank, position in enumerate(
                    sql.execute(text("SELECT position FROM people_faces ORDER BY position")).scalars()
                )
                if rank in ranks
            ]
        sample = [
            feature
            for start in range(0, len(positions), 500)
            for feature in sql.execute(query, {"positions": positions[start : start + 500]}).scalars()
        ]
        require(len(sample) == len(positions), "PEOPLE_INDEX_INVALID")
        index.train(_units(np, sample))
        del sample
    segments = []
    rows = chain(sql.execute(text("SELECT id,asset_id,feature FROM people_faces ORDER BY position")), additions)
    with closing(sqlite3.connect(staged / MEMBERS)) as members, members:
        members.execute(
            "CREATE TABLE mapping(ordinal INTEGER PRIMARY KEY,face_id TEXT UNIQUE NOT NULL,"
            "asset_id TEXT NOT NULL,feature_hash TEXT NOT NULL)"
        )
        for start in range(0, count, SHARD_ROWS):
            stop = min(count, start + SHARD_ROWS)
            shard = faiss.clone_index(index)
            for offset in range(start, stop, 1024):
                require(not stopping(), "TASK_CANCELLED")
                batch = list(islice(rows, min(1024, stop - offset)))
                shard.add(_units(np, [row.feature for row in batch]))
                members.executemany(
                    "INSERT INTO mapping VALUES(?,?,?,?)",
                    [
                        (ordinal, row.id, row.asset_id, sha256(row.feature).hexdigest())
                        for ordinal, row in enumerate(batch, start=offset)
                    ],
                )
            require(shard.ntotal == stop - start, "PEOPLE_INDEX_INVALID")
            if count > SHARD_ROWS and isinstance(shard, faiss.IndexIVFFlat):
                name = f"index-{len(segments):04d}.ivf"
                _write_ivf(staged / name, shard, faiss, np)
            else:
                name = INDEX if count <= SHARD_ROWS else f"index-{len(segments):04d}.faiss"
                faiss.write_index(shard, str(staged / name))
            segments.append({"name": name, "count": int(shard.ntotal)})
            del shard
    files = {MEMBERS, *(segment["name"] for segment in segments)}
    for name in files:
        with (staged / name).open("r+b") as stream:
            os.fsync(stream.fileno())
    return {
        "generation": generation,
        "recipe": RECIPE,
        "count": count,
        "watermark": watermark,
        "files": {name: file_digest(staged / name) for name in sorted(files)},
        **({"segments": segments} if len(segments) > 1 else {}),
    }


def _write_ivf(path, index, faiss, np):
    """Persist the FAISS coarse quantizer and read-only full-precision postings."""
    lists = index.invlists
    size = [int(lists.list_size(i)) for i in range(index.nlist)]
    offsets = np.cumsum([0, *size], dtype="<i8")
    require(int(offsets[-1]) == index.ntotal and lists.code_size == VECTOR_BYTES, "PEOPLE_INDEX_INVALID")
    centroids = index.quantizer.reconstruct_n(0, index.nlist).astype("<f4", copy=False)
    with path.open("xb") as stream:
        stream.write(IVF_HEADER.pack(IVF_MAGIC, DIM, index.nlist, index.ntotal))
        offsets.tofile(stream)
        centroids.tofile(stream)
        for i, count in enumerate(size):
            if count:
                ids = lists.get_ids(i)
                try:
                    faiss.rev_swig_ptr(ids, count).astype("<i8", copy=False).tofile(stream)
                finally:
                    lists.release_ids(i, ids)
        for i, count in enumerate(size):
            if count:
                codes = lists.get_codes(i)
                try:
                    faiss.rev_swig_ptr(codes, count * VECTOR_BYTES).tofile(stream)
                finally:
                    lists.release_codes(i, codes)


class MappedInvertedFile:
    def __init__(self, path, expected_count, probes, np):
        with path.open("rb") as stream:
            header = stream.read(IVF_HEADER.size)
            require(len(header) == IVF_HEADER.size, "PEOPLE_INDEX_INVALID")
            magic, dim, splits, count = IVF_HEADER.unpack(header)
            require(
                magic == IVF_MAGIC and dim == DIM and 0 < splits <= 256 and count == expected_count,
                "PEOPLE_INDEX_INVALID",
            )
            offsets_end = IVF_HEADER.size + (splits + 1) * 8
            ids_start = offsets_end + splits * VECTOR_BYTES
            vectors_start = ids_start + count * 8
            require(path.stat().st_size == vectors_start + count * VECTOR_BYTES, "PEOPLE_INDEX_INVALID")
            self.offsets = np.fromfile(stream, dtype="<i8", count=splits + 1)
            require(
                self.offsets[0] == 0
                and self.offsets[-1] == count
                and bool(np.all(np.diff(self.offsets) >= 0)),
                "PEOPLE_INDEX_INVALID",
            )
            self.centroids = np.fromfile(stream, dtype="<f4", count=splits * DIM).reshape(splits, DIM)
        self.ids = np.memmap(path, dtype="<i8", mode="r", offset=ids_start, shape=(count,))
        self.vectors = np.memmap(path, dtype="<f4", mode="r", offset=vectors_start, shape=(count, DIM))
        self.ntotal, self.probes, self.np = count, min(splits, probes), np

    def search(self, query, limit):
        np = self.np
        vector = query[0]
        if self.probes == len(self.centroids):
            values = np.einsum("ij,j->i", self.vectors, vector)
            wanted = min(limit, len(values))
            cut = np.partition(values, len(values) - wanted)[-wanted]
            possible = np.flatnonzero(values >= cut)
            order = possible[np.lexsort((self.ids[possible], -values[possible]))[:limit]]
            return values[order][None, :], self.ids[order][None, :]
        clusters = np.argsort(-np.einsum("ij,j->i", self.centroids, vector), kind="stable")[: self.probes]
        scores, ids = [], []
        for cluster in clusters:
            lo, hi = self.offsets[cluster : cluster + 2]
            if lo != hi:
                scores.append(np.einsum("ij,j->i", self.vectors[lo:hi], vector))
                ids.append(self.ids[lo:hi])
        if not scores:
            return np.empty((1, 0), dtype=np.float32), np.empty((1, 0), dtype=np.int64)
        values = np.concatenate(scores)
        ordinals = np.concatenate(ids)
        ranked = np.lexsort((ordinals, -values))[:limit]
        return values[ranked][None, :], ordinals[ranked][None, :]


class PeopleCandidates:
    def __init__(self, data_dir, *, probes=None):
        self.root = data_dir / ROOT
        self.probes = probes
        self.lock = Lock()
        self.active = None
        self.index = None
        self.segments = ()
        self.mapped = ()
        self.stamp = None

    def search(self, tx, face, limit, *, neighbors_only=False):
        try:
            pointer = active_pointer(tx)
            require(pointer, "PEOPLE_ANN_UNAVAILABLE", "需先构建人物候选索引。", status=503)
            return self._search(tx, pointer, face, limit, neighbors_only)
        except (OSError, ValueError, sqlite3.DatabaseError, RuntimeError) as exc:
            raise PVIError("PEOPLE_INDEX_INVALID", "人物候选索引无法读取，请重建。", 409) from exc
        except MemoryError as exc:
            raise PVIError("PEOPLE_ANN_CAPACITY_EXCEEDED", "人物候选索引超出当前内存预算。", 409) from exc

    def _open(self, pointer, faiss, np):
        folder = self.root / pointer["generation"]
        stamp = []
        for name in sorted(pointer["files"]):
            path = folder / name
            require(not has_link(path), "PEOPLE_INDEX_INVALID")
            stat = path.stat()
            stamp.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))
        if pointer != self.active:
            self.active, self.index, self.segments, self.mapped = None, None, (), ()
            require(not has_link(folder), "PEOPLE_INDEX_INVALID")
            for name, digest in pointer["files"].items():
                path = folder / name
                require(not has_link(path) and file_digest(path) == digest, "PEOPLE_INDEX_INVALID")
            segments = pointer.get("segments", [{"name": INDEX, "count": pointer["count"]}])
            sizes = [(folder / segment["name"]).stat().st_size for segment in segments]
            _read_budget(max(sizes) + 512 * 1024**2)
            self.index = self._load_segment(folder, segments[0], faiss) if len(segments) == 1 else None
            if all(segment["name"].endswith(".ivf") for segment in segments) and sum(
                sizes
            ) + 512 * 1024**2 <= min(12 * GIB, psutil.virtual_memory().available - RAM_RESERVE):
                self.mapped = tuple(self._map_segment(folder, segment, np) for segment in segments)
            self.active, self.segments, self.stamp = pointer, tuple(segments), stamp
        else:
            require(stamp == self.stamp, "PEOPLE_INDEX_INVALID", "人物候选索引文件已变化，请重建。")
        return folder

    def _load_segment(self, folder, segment, faiss):
        index = faiss.read_index(str(folder / segment["name"]))
        require(
            isinstance(index, (faiss.IndexFlatIP, faiss.IndexIVFFlat))
            and index.d == DIM
            and index.ntotal == segment["count"]
            and index.metric_type == faiss.METRIC_INNER_PRODUCT,
            "PEOPLE_INDEX_INVALID",
        )
        if isinstance(index, faiss.IndexIVFFlat):
            index.nprobe = min(self.probes or IVF_PROBES, index.nlist)
        return index

    def _map_segment(self, folder, segment, np):
        return MappedInvertedFile(
            folder / segment["name"], segment["count"], self.probes or MAPPED_IVF_PROBES, np
        )

    def _loaded_indexes(self, folder, faiss, np):
        if self.index is not None:
            yield self.index
        elif self.mapped:
            yield from self.mapped
        else:
            for segment in self.segments:
                if segment["name"].endswith(".ivf"):
                    yield self._map_segment(folder, segment, np)
                else:
                    yield self._load_segment(folder, segment, faiss)

    def _search(self, tx, pointer, face, limit, neighbors_only=False):
        sql = tx.connection
        query = sql.execute(
            text(f"SELECT p.id,p.asset_id,p.feature FROM people_faces p WHERE p.id=:face AND {ELIGIBLE}"),
            {"face": face},
        ).first()
        require(query is not None, "NOT_FOUND", "人物已不可用", status=404)
        watermark = delta_watermark(tx, pointer)
        changed = (
            sql.execute(
                text("SELECT DISTINCT face_id FROM people_face_changes WHERE seq>:seq"),
                {"seq": pointer["watermark"]},
            )
            .scalars()
            .all()
        )
        candidates = {row.id: row for row in _visible_faces(sql, changed) if row.id != face}
        faiss, np = _dependencies()
        query_unit = _units(np, [query.feature])
        with self.lock:
            folder = self._open(pointer, faiss, np)
            base_count = pointer["count"]
            maximum = min(base_count, MAX_CANDIDATES)
            count = min(maximum, max(96, limit * 2 + 1))
            with closing(
                sqlite3.connect((folder / MEMBERS).as_uri() + "?mode=ro&immutable=1", uri=True)
            ) as members:
                while True:
                    hits, approximate = _segment_hits(
                        self._loaded_indexes(folder, faiss, np), query_unit, count, faiss
                    )
                    base = _base_candidates(sql, members, [ordinal for _, ordinal in hits], face, candidates)
                    if count >= maximum or len(base) + len(candidates) >= limit:
                        break
                    count = min(count * 2, maximum)
            candidates.update(base)
        tail_distance = (
            (29.18642234802246 - 29.186418533325195 * hits[-1][0]) / 58.37284469604492 if hits else 1
        )
        tail_matches = len(hits) == count and tail_distance <= THRESHOLD
        rows, nearest, tree, overflow = _rank(np, query, query_unit, candidates.values(), limit, neighbors_only)
        return {
            "generation": pointer["generation"],
            "watermark": watermark,
            "delta": len(changed),
            "candidate_mode": "approximate" if approximate or count < base_count else "exact",
            "truncated": bool(overflow or (count < base_count and tail_matches)),
            "radius_complete": not approximate and count == base_count and not overflow,
            "threshold": THRESHOLD,
            "items": rows,
            "nearest": nearest,
            "local_tree": tree,
        }


def _segment_hits(indexes, query, count, faiss):
    combined = []
    offset = 0
    approximate = False
    for index in indexes:
        approximate |= isinstance(index, (faiss.IndexIVFFlat, MappedInvertedFile))
        scores, ordinals = index.search(query, min(count, index.ntotal))
        combined.extend(
            (float(score), int(position) + offset)
            for score, position in zip(scores[0], ordinals[0], strict=True)
            if position >= 0
        )
        offset += index.ntotal
        del index
    return sorted(combined, key=lambda hit: (-hit[0], hit[1]))[:count], approximate


def _visible_faces(sql, ids):
    query = text(f"SELECT p.id,p.asset_id,p.feature FROM people_faces p WHERE p.id IN :ids AND {ELIGIBLE}")
    statement = query.bindparams(bindparam("ids", expanding=True))
    for start in range(0, len(ids), 500):
        yield from sql.execute(statement, {"ids": ids[start : start + 500]})


def _base_candidates(sql, members, positions, face, delta):
    mapping = {}
    ids = [int(position) for position in positions if position >= 0]
    for start in range(0, len(ids), 500):
        batch = ids[start : start + 500]
        for identity, asset, digest in members.execute(
            f"SELECT face_id,asset_id,feature_hash FROM mapping WHERE ordinal IN ({','.join('?' for _ in batch)})",
            batch,
        ):
            mapping[identity] = (asset, digest)
    require(len(mapping) == len(ids), "PEOPLE_INDEX_INVALID")
    eligible = [identity for identity in mapping if identity != face and identity not in delta]
    return {
        row.id: row
        for row in _visible_faces(sql, eligible)
        if (row.asset_id, sha256(row.feature).hexdigest()) == mapping[row.id]
    }


def _rank(np, query, unit, candidates, limit, neighbors_only=False):
    candidates = list(candidates)
    if not candidates:
        return [], [], {"faces": [query.id], "merges": []}, False
    vectors = _units(np, [row.feature for row in candidates])
    distances = _distance(np, unit, vectors)[0]
    ranked = sorted(range(len(candidates)), key=lambda i: (distances[i], candidates[i].id))
    nearest = [
        {"face_id": candidates[i].id, "asset_id": candidates[i].asset_id, "distance": float(distances[i])}
        for i in ranked[:limit]
    ]
    if neighbors_only:
        return [], nearest, None, len(ranked) > limit
    selected = [i for i in ranked[:limit] if distances[i] <= THRESHOLD]
    rows = nearest[: len(selected)]
    overflow = len(ranked) > limit and distances[ranked[limit]] <= THRESHOLD
    members = [query.id, *(item["face_id"] for item in rows)]
    vectors = np.concatenate((unit, vectors[selected]))
    distances = _distance(np, vectors, vectors)
    return (
        rows,
        nearest,
        {"faces": members, "merges": _complete_link((distances + distances.T) / 2)},
        overflow,
    )


def _complete_link(distances):
    """Exact deterministic complete linkage on the selected bounded neighborhood."""
    from heapq import heappop, heappush

    n = len(distances)
    links = {(i, j): float(distances[i, j]) for i in range(n) for j in range(i + 1, n)}
    queue = []
    for (a, b), value in links.items():
        heappush(queue, (value, a, b))
    sizes = dict.fromkeys(range(n), 1)
    merges = []
    while len(sizes) > 1:
        distance, a, b = heappop(queue)
        if a not in sizes or b not in sizes:
            continue
        size = sizes.pop(a) + sizes.pop(b)
        combined = n + len(merges)
        for i in sizes:
            value = max(links[tuple(sorted((a, i)))], links[tuple(sorted((b, i)))])
            links[i, combined] = value
            heappush(queue, (value, i, combined))
        sizes[combined] = size
        merges.append([a, b, distance, size])
    return merges
