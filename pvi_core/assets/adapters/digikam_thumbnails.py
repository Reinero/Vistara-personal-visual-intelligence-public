"""Read-through access to digiKam's optional SQLite thumbnail cache."""

import hashlib
import io
import re
import sqlite3
import struct
import subprocess
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import closing, nullcontext
from datetime import datetime
from pathlib import Path
from threading import BoundedSemaphore, Lock

from PIL import Image

from pvi_core.assets.adapters.digikam_decoder_pool import ResidentPgfPaused
from pvi_core.assets.raster import DiskRaster

MAX_BLOB = 4 * 1024 * 1024
MAX_EDGE = 2048
DECODE_CACHE_BYTES = 32 * 1024 * 1024
DECODE_CACHE_ENTRIES = 256
REF = re.compile(r"digikam-v1-([0-9]{2,4})/([a-f0-9]{64})-([0-9]{1,19})-([a-f0-9]{64})-([1-8])\.png")
ROTATE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def hash_candidates(source, size):
    # DImg::createUniqueHashV2 / V3. These values locate cache entries only.
    first_size = min(size, 100 * 1024)
    remaining = size - first_size
    block = min(remaining, 25 * 1024)
    step = (remaining - block) // 5 + 1
    with (source.path.open("rb") if isinstance(source, DiskRaster) else io.BytesIO(source)) as stream:
        first = stream.read(first_size)
        v3 = hashlib.md5(first, usedforsecurity=False)
        for part in range(1, 6):
            if not block:
                break
            offset = min(first_size + part * step, size - block)
            stream.seek(offset)
            v3.update(stream.read(block))
            if offset + block == size:
                break
        stream.seek(size - first_size)
        v2 = hashlib.md5(first + stream.read(first_size), usedforsecurity=False)
    return v3.hexdigest(), v2.hexdigest()


def pgf_size(raw):
    if len(raw) >= 24 and raw[:3] == b"PGF" and raw[18:20] == b"\x20\x04":
        width, height = struct.unpack_from("<II", raw, 8)
        if 0 < width <= MAX_EDGE and 0 < height <= MAX_EDGE:
            return width, height
    return None


class DigiKamThumbnails:
    def __init__(self, database, decoder, *, slots=None, decode_cache_bytes=DECODE_CACHE_BYTES, resident=None):
        self.database = Path(database)
        self.decoder = Path(decoder)
        self.slots = slots or BoundedSemaphore(2)
        self.resident = resident
        self._decode_lock = Lock()
        self._inflight: dict[tuple, Future[bytes | None]] = {}
        self._completed: OrderedDict[tuple, bytes] = OrderedDict()
        self._completed_bytes = 0
        self._decode_cache_bytes = max(0, decode_cache_bytes)

    def connect(self):
        return closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=0.15))

    def reference(self, source, stat, digest, orientation, size, edge, *, db=None):
        if not self.decoder.is_file():
            return None
        try:
            modified = stat.st_mtime_ns // 1_000_000
            hashes = hash_candidates(source, stat.st_size)
            with (self.connect() if db is None else nullcontext(db)) as connection:
                rows = connection.execute(
                    """SELECT t.id, t.modificationDate, t.orientationHint, t.data
                    FROM UniqueHashes u JOIN Thumbnails t ON t.id=u.thumbId
                    WHERE u.fileSize=? AND u.uniqueHash IN (?,?) AND length(t.data) BETWEEN 24 AND ?""",
                    (stat.st_size, *hashes, MAX_BLOB),
                ).fetchall()
            for identity, recorded, hint, raw in rows:
                if (hint or 1) != orientation:
                    continue
                stamp = datetime.fromisoformat(recorded)
                if round(stamp.timestamp() * 1000) != modified:
                    continue
                dimensions = pgf_size(raw)
                if dimensions is None:
                    continue
                if orientation >= 5:
                    dimensions = dimensions[::-1]
                width, height = size
                target = min(max(size), edge)
                if max(dimensions) < target or abs(dimensions[0] * height - dimensions[1] * width) > max(size):
                    continue
                return f"digikam-v1-{edge}/{digest}-{identity}-{hashlib.sha256(raw).hexdigest()}-{orientation}.png"
        except sqlite3.Error:
            if db is not None:
                raise
            return None
        except (OSError, ValueError, TypeError, OverflowError):
            return None
        return None

    def read(self, ref):
        match = REF.fullmatch(ref)
        if not match:
            return None
        edge, _, identity, fingerprint, orientation = match.groups()
        edge = int(edge)
        if not 64 <= edge <= MAX_EDGE:
            return None
        try:
            with self.connect() as db:
                row = db.execute(
                    "SELECT data FROM Thumbnails WHERE id=? AND length(data) BETWEEN 24 AND ?",
                    (int(identity), MAX_BLOB),
                ).fetchone()
            if not row or hashlib.sha256(row[0]).hexdigest() != fingerprint:
                return None
            raw = row[0]
            dimensions = pgf_size(raw)
            if dimensions is None:
                return None
            orientation = int(orientation)
            try:
                decoder = self.decoder.stat()
                decoder_version = (decoder.st_dev, decoder.st_ino, decoder.st_size,
                                   decoder.st_mtime_ns, decoder.st_ctime_ns)
            except OSError:
                decoder_version = None
            key = (fingerprint, edge, orientation, decoder_version)
            # Validate the current BLOB before using a completed or pending decode.
            with self._decode_lock:
                cached = self._completed.get(key)
                if cached is not None:
                    self._completed.move_to_end(key)
                    return cached
                pending = self._inflight.get(key)
                owns_decode = pending is None
                if owns_decode:
                    self._inflight[key] = pending = Future()
            if not owns_decode:
                return pending.result()
            try:
                output = self._decode(raw, dimensions, edge, orientation)
                if output and decoder_version is not None and len(output) <= self._decode_cache_bytes:
                    with self._decode_lock:
                        while (self._completed_bytes + len(output) > self._decode_cache_bytes
                               or len(self._completed) >= DECODE_CACHE_ENTRIES):
                            _, removed = self._completed.popitem(last=False)
                            self._completed_bytes -= len(removed)
                        self._completed[key] = output
                        self._completed_bytes += len(output)
                pending.set_result(output)
                return output
            except BaseException as exc:
                pending.set_exception(exc)
                raise
            finally:
                with self._decode_lock:
                    del self._inflight[key]
        except (sqlite3.Error, OSError, ValueError, OverflowError, subprocess.SubprocessError):
            return None

    def _decode(self, raw, dimensions, edge, orientation):
        with self.slots:
            decoded = None
            if self.resident is not None:
                try:
                    decoded = self.resident.decode(raw, dimensions)
                except ResidentPgfPaused:
                    return None
                except OSError:
                    pass
            if decoded is None:
                decoded = subprocess.run(
                    [str(self.decoder)],
                    input=raw,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=3,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                ).stdout
        width, height = dimensions
        if len(decoded) != 8 + width * height * 4 or struct.unpack_from("<II", decoded) != dimensions:
            return None
        image = Image.frombytes("RGBA", dimensions, decoded[8:], "raw", "BGRA")
        if orientation in ROTATE:
            image = image.transpose(ROTATE[orientation])
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, "PNG", compress_level=1)
        return output.getvalue()
