"""Read and stage immutable, versioned packs of canonical prediction JSON."""

import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
from collections import OrderedDict
from contextlib import closing
from pathlib import Path

FORMAT_VERSION = 1
MAX_RECORD_BYTES = 16 * 1024**2
DISK_RESERVE = 8 * 1024**3
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
PACK_ROOT = "tag-predictions/pack-v1"
PACK_REF = re.compile(rf"{PACK_ROOT}/([a-f0-9]{{32}})/([a-f0-9]{{64}})\.json\Z")
PACK_MEMBER = re.compile(rf"{PACK_ROOT}/[a-f0-9]{{32}}/(?:index\.sqlite3|[0-9]{{8}}\.zst)\Z")


def _compressor():
    try:
        from compression.zstd import compress
    except ImportError:
        import zstandard

        return zstandard.ZstdCompressor(level=3).compress
    return lambda raw: compress(raw, level=3)


def _decompress(frame, raw_size):
    try:
        from compression.zstd import ZstdDecompressor
    except ImportError:
        import zstandard

        try:
            if zstandard.get_frame_parameters(frame).content_size != raw_size:
                raise ValueError("Prediction frame size does not match its index")
            return zstandard.ZstdDecompressor().decompress(
                frame,
                max_output_size=raw_size,
                allow_extra_data=False,
            )
        except zstandard.ZstdError as exc:
            raise ValueError("Prediction frame cannot be decoded") from exc
    decoder = ZstdDecompressor()
    raw = decoder.decompress(frame, max_length=raw_size + 1)
    if not decoder.eof or decoder.unused_data:
        raise ValueError("Prediction frame does not have exactly one bounded payload")
    return raw


FRAME_REF = re.compile(r"tag-predictions/([a-f0-9]{64})\.json\.zst\Z")


def encode_output(raw):
    # Small fixtures and model environments without the optional codec retain the legacy reader.
    if len(raw) < 8192 or len(raw) > MAX_RECORD_BYTES:
        return raw, ".json"
    try:
        compress = _compressor()
    except ImportError:
        return raw, ".json"
    frame = len(raw).to_bytes(4, "big") + compress(raw)
    return (frame, ".json.zst") if len(frame) < len(raw) else (raw, ".json")


def read_frame(path, digest):
    if path.name != digest + ".json.zst" or not DIGEST.fullmatch(digest):
        raise ValueError("Unexpected prediction frame name")
    with path.open("rb") as handle:
        size = int.from_bytes(handle.read(4), "big")
        if not 0 < size <= MAX_RECORD_BYTES:
            raise ValueError("Invalid prediction size")
        data = handle.read(MAX_RECORD_BYTES + 1)
        if len(data) > MAX_RECORD_BYTES:
            raise ValueError("Oversized prediction frame")
    raw = _decompress(data, size)
    if len(raw) != size or _sha(raw) != digest:
        raise ValueError("Prediction digest mismatch")
    return raw


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


class PredictionPack:
    def __init__(self, folder):
        self.folder = Path(folder).resolve()
        self.streams = OrderedDict()
        self.index = sqlite3.connect(
            (self.folder / "index.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True
        )
        if self.index.execute("PRAGMA user_version").fetchone()[0] != FORMAT_VERSION:
            self.close()
            raise ValueError("Unsupported prediction pack format")

    def close(self):
        for stream in self.streams.values():
            stream.close()
        self.streams.clear()
        self.index.close()

    def _stream(self, shard):
        if shard in self.streams:
            self.streams.move_to_end(shard)
            return self.streams[shard]
        path = self.folder / f"{shard:08d}.zst"
        if path.resolve() != path:
            raise ValueError("Unsafe prediction shard path")
        stream = self.streams[shard] = path.open("rb")
        if len(self.streams) > 16:
            _, old = self.streams.popitem(last=False)
            old.close()
        return stream

    def read(self, digest, *, registered=None, admit=None, consumed=None):
        record = self.index.execute(
            "SELECT shard,position,compressed_bytes,raw_bytes,storage_sha256 FROM frames WHERE logical_sha256=?",
            (digest,),
        ).fetchone()
        if record is None:
            raise KeyError(digest)
        shard, offset, compressed_size, raw_size, storage_digest = record
        if (
            type(shard) is not int
            or shard < 0
            or type(offset) is not int
            or offset < 0
            or type(compressed_size) is not int
            or not 0 < compressed_size <= MAX_RECORD_BYTES
            or type(raw_size) is not int
            or not 0 < raw_size <= MAX_RECORD_BYTES
        ):
            raise ValueError("Invalid prediction frame bounds")
        if registered is not None and not registered(f"{shard:08d}.zst"):
            raise ValueError("Prediction shard is absent from the backup manifest")
        if admit is not None:
            admit(compressed_size, raw_size)
        stream = self._stream(shard)
        if offset + compressed_size > os.fstat(stream.fileno()).st_size:
            raise ValueError("Truncated prediction shard")
        stream.seek(offset)
        frame = stream.read(compressed_size)
        if consumed is not None:
            consumed(len(frame))
        if _sha(frame) != storage_digest:
            raise ValueError("Prediction frame checksum mismatch")
        raw = _decompress(frame, raw_size)
        if len(raw) != raw_size or _sha(raw) != digest:
            raise ValueError("Prediction content checksum or length mismatch")
        return raw


def _file_records(paths):
    for path in paths:
        digest = path.name.split(".", 1)[0]
        if not DIGEST.fullmatch(digest) or path.resolve() != path.absolute():
            raise ValueError("Invalid source prediction path")
        if path.suffix == ".zst":
            yield digest, read_frame(path, digest)
        else:
            with path.open("rb") as handle:
                yield digest, handle.read(MAX_RECORD_BYTES + 1)


def _stage(folder, records, shard_bytes):
    compress = _compressor()
    count = source_bytes = packed_bytes = 0
    shard = -1
    stream = None
    try:
        with closing(sqlite3.connect(folder / "index.sqlite3")) as index, index:
            index.execute(f"PRAGMA user_version={FORMAT_VERSION}")
            index.execute(
                "CREATE TABLE frames(logical_sha256 TEXT PRIMARY KEY,shard INTEGER NOT NULL,"
                "position INTEGER NOT NULL,compressed_bytes INTEGER NOT NULL,raw_bytes INTEGER NOT NULL,"
                "storage_sha256 TEXT NOT NULL) WITHOUT ROWID"
            )
            for digest, raw in records:
                if (
                    not DIGEST.fullmatch(digest)
                    or not 0 < len(raw) <= MAX_RECORD_BYTES
                    or _sha(raw) != digest
                ):
                    raise ValueError("Source prediction exceeds envelope or digest differs")
                frame = compress(raw)
                if len(frame) > min(shard_bytes, MAX_RECORD_BYTES):
                    raise ValueError("Prediction frame exceeds shard budget")
                if shutil.disk_usage(folder).free < DISK_RESERVE + len(frame):
                    raise ValueError("Insufficient prediction pack disk space")
                if stream is None or stream.tell() + len(frame) > shard_bytes:
                    if stream is not None:
                        stream.flush()
                        os.fsync(stream.fileno())
                        stream.close()
                    shard += 1
                    stream = (folder / f"{shard:08d}.zst").open("xb")
                index.execute(
                    "INSERT INTO frames VALUES(?,?,?,?,?,?)",
                    (digest, shard, stream.tell(), len(frame), len(raw), _sha(frame)),
                )
                stream.write(frame)
                count += 1
                source_bytes += len(raw)
                packed_bytes += len(frame)
            if stream is None:
                raise ValueError("No prediction inputs")
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        if stream is not None:
            stream.close()
    return {"records": count, "source_bytes": source_bytes, "packed_bytes": packed_bytes, "shards": shard + 1}


def build_pack(destination, paths, shard_bytes):
    return build_pack_records(destination, _file_records(paths), shard_bytes)


def build_pack_records(destination, records, shard_bytes):
    """Verify every staged frame before publishing a new generation directory."""
    if destination.exists():
        raise FileExistsError(destination)
    if shard_bytes < 1:
        raise ValueError("Shard limit must be positive")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="prediction-staging-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "generation"
        staged.mkdir()
        stats = _stage(staged, records, shard_bytes)
        with closing(PredictionPack(staged)) as pack:
            for (digest,) in pack.index.execute("SELECT logical_sha256 FROM frames ORDER BY shard,position"):
                pack.read(digest)
        stats["index_bytes"] = (staged / "index.sqlite3").stat().st_size
        staged.rename(destination)
    return stats


class PredictionPackReaders:
    """Reuse open generation handles within a single validation or projection run."""

    def __init__(self, root, files=None):
        self.root = root.resolve()
        self.files = files
        self.readers = OrderedDict()

    def _reader(self, ref, digest):
        reference = PACK_REF.fullmatch(ref)
        if not reference or reference[2] != digest:
            raise ValueError("Invalid prediction pack reference")
        relative = f"{PACK_ROOT}/{reference[1]}"
        if relative not in self.readers:
            folder = self.root / relative
            if folder.resolve() != folder or (folder / "index.sqlite3").resolve() != folder / "index.sqlite3":
                raise ValueError("Unsafe prediction pack path")
            if self.files is not None and f"{relative}/index.sqlite3" not in self.files:
                raise ValueError("Prediction index is absent from the backup manifest")
            self.readers[relative] = PredictionPack(folder)
            if len(self.readers) > 4:
                _, old = self.readers.popitem(last=False)
                old.close()
        self.readers.move_to_end(relative)
        return relative, self.readers[relative]

    def read_order(self, selected):
        """Use physical shard order within a bounded publication chunk, never across jobs."""
        if len(selected) < 2:
            return selected

        def position(pair):
            ref = pair[1]
            path, digest = ref["output_ref"], ref["checksum"]
            if not path.startswith(PACK_ROOT + "/"):
                return ("", 0, ref["created_at"])
            relative, reader = self._reader(path, digest)
            row = reader.index.execute(
                "SELECT shard,position FROM frames WHERE logical_sha256=?", (digest,)
            ).fetchone()
            if not row or not all(type(n) is int for n in row):
                raise ValueError("Invalid prediction frame location")
            return (relative, *row)

        try:
            return sorted(selected, key=position)
        except (KeyError, ValueError, OSError, sqlite3.DatabaseError):
            # Ordering is only a hint. Normal reads still validate every referenced frame.
            return selected

    def read(self, ref, digest, *, admit=None, consumed=None):
        relative, reader = self._reader(ref, digest)
        registered = None if self.files is None else lambda name: f"{relative}/{name}" in self.files
        return reader.read(digest, registered=registered, admit=admit, consumed=consumed)

    def close(self):
        for reader in self.readers.values():
            reader.close()
        self.readers.clear()
