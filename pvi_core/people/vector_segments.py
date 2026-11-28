"""Export stable people observations to verified FP32 segments for a shadow index."""

import hashlib
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from pvi_core.people.capacity import DISK_RESERVE, VECTOR_BYTES

FORMAT = 1
ROWS_PER_SEGMENT = 16_384


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def segment_path(root, segment):
    if type(segment) is not int or segment < 0:
        raise ValueError("Invalid people segment ID")
    path = root / f"{segment:08d}.f32"
    if path.is_symlink() or (path.exists() and path.resolve() != path):
        raise ValueError("Unsafe vector segment path")
    return path


class VectorSegments:
    def __init__(self, root):
        self.root = root.resolve()
        self.index = sqlite3.connect(
            (self.root / "index.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True
        )
        if self.index.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
            self.close()
            raise ValueError("Unsupported people segment format")

    def close(self):
        self.index.close()

    def verify(self):
        if self.index.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("People observation index is corrupt")
        segment_count = observation_count = 0
        for segment, rows, digest in self.index.execute(
            "SELECT segment,rows,sha256 FROM segments ORDER BY segment"
        ):
            path = segment_path(self.root, segment)
            if (
                segment != segment_count
                or not 0 < rows <= ROWS_PER_SEGMENT
                or path.stat().st_size != rows * VECTOR_BYTES
                or file_digest(path) != digest
            ):
                raise ValueError("People segment verification failed")
            segment_count += 1
            observation_count += rows
        revision, records = self.index.execute("SELECT revision,records FROM generation").fetchone()
        mapped, start, end = self.index.execute(
            "SELECT COUNT(*),MIN(position),MAX(position) FROM observations"
        ).fetchone()
        if (
            records != observation_count
            or records != mapped
            or (mapped and (start != 0 or end != mapped - 1))
        ):
            raise ValueError("People observation index length differs")
        return dict(revision=revision, observations=records, segments=segment_count)

    def feature(self, identity):
        row = self.index.execute("SELECT position FROM observations WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise KeyError(identity)
        segment, offset = divmod(row[0], ROWS_PER_SEGMENT)
        with segment_path(self.root, segment).open("rb") as stream:
            stream.seek(offset * VECTOR_BYTES)
            payload = stream.read(VECTOR_BYTES)
        if len(payload) != VECTOR_BYTES:
            raise ValueError("Truncated people vector")
        return payload


def _write(root, source):
    with closing(sqlite3.connect(root / "index.sqlite3")) as index, index:
        index.executescript(
            f"PRAGMA user_version={FORMAT};"
            "CREATE TABLE generation(revision INTEGER NOT NULL,records INTEGER NOT NULL);"
            "CREATE TABLE segments(segment INTEGER PRIMARY KEY,rows INTEGER NOT NULL,sha256 TEXT NOT NULL);"
            "CREATE TABLE observations(position INTEGER PRIMARY KEY,id TEXT UNIQUE NOT NULL,"
            "asset_id TEXT NOT NULL,box TEXT NOT NULL);"
        )
        revision = source.execute("SELECT revision FROM people_index").fetchone()[0]
        count = source.execute("SELECT COUNT(*) FROM people_faces").fetchone()[0]
        if shutil.disk_usage(root).free < DISK_RESERVE + count * (VECTOR_BYTES + 512):
            raise ValueError("Insufficient people vector export disk space")
        rows = source.execute("SELECT position,id,asset_id,box,feature FROM people_faces ORDER BY position")
        for start in range(0, count, ROWS_PER_SEGMENT):
            segment = start // ROWS_PER_SEGMENT
            ids = []
            digest = hashlib.sha256()
            with segment_path(root, segment).open("xb") as stream:
                for expected in range(start, min(start + ROWS_PER_SEGMENT, count)):
                    position, identity, asset, box, feature = next(rows)
                    if position != expected or len(feature) != VECTOR_BYTES:
                        raise ValueError("Legacy people vector layout differs")
                    stream.write(feature)
                    digest.update(feature)
                    ids.append((position, identity, asset, box))
                stream.flush()
                os.fsync(stream.fileno())
            index.executemany("INSERT INTO observations VALUES(?,?,?,?)", ids)
            index.execute("INSERT INTO segments VALUES(?,?,?)", (segment, len(ids), digest.hexdigest()))
        index.execute("INSERT INTO generation VALUES(?,?)", (revision, count))


def export_people_vectors(database, target):
    if target.exists():
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory(prefix="people-vectors-", dir=target.parent) as temporary:
        staged = Path(temporary) / "generation"
        staged.mkdir()
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
            source.execute("BEGIN")
            _write(staged, source)
        with closing(VectorSegments(staged)) as generation:
            stats = generation.verify()
        staged.rename(target)
    return stats
