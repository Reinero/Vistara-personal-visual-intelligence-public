"""Disposable, byte-verified external decode results shared by model processes."""

import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

from filelock import FileLock, Timeout

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import directory_guard, has_link

MAX_BYTES = 128 * 1024**2
MAX_HEADER = 1024
OWNED = re.compile(r"[0-9a-f]{64}\.raster\Z")
OWNED_TEMPORARY = re.compile(r"[0-9a-f]{64}\.[0-9a-f-]{36}\.tmp\Z")
ACTIVE = ContextVar("external_model_decode_cache", default=None)
TAGGER_RASTER = ContextVar("tagger_raster", default=False)


@contextmanager
def model_decode_cache(data_dir, *, tagger=False):
    token = ACTIVE.set(Path(data_dir) / "model-decode-cache")
    tagger_token = TAGGER_RASTER.set(tagger)
    try:
        yield
    finally:
        TAGGER_RASTER.reset(tagger_token)
        ACTIVE.reset(token)


@contextmanager
def large_tagger_png_heap():
    """Reserve one raised-budget conversion across this user's workers."""
    from psutil import Error, Process, virtual_memory

    gib = 1024**3
    with ExitStack() as stack:
        try:
            scratch = Path(tempfile.gettempdir())
            lock = scratch / "pvi-tagger-png-heap.lock"
            stack.enter_context(directory_guard(scratch))
            allowed = not has_link(lock) and virtual_memory().available >= 8 * gib
            allowed = allowed and Process().memory_info().rss <= 6 * gib
            if allowed:
                stack.enter_context(FileLock(str(lock), timeout=0))
        except (OSError, Error, Timeout, PVIError):
            allowed = False
        yield allowed


@lru_cache(maxsize=4)
def _binary_digest(binary, device, inode, size, modified):
    with open(binary, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _make_key(decode, source_digest, fmt, edge, max_pixels, size):
    binary = shutil.which("magick")
    if not binary:
        return None
    info = Path(binary).stat()
    converter = _binary_digest(binary, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    implementation = hashlib.sha256(inspect.getsource(decode).encode()).hexdigest()
    # The desktop cancellation callback is inactive in the model cache.
    # Only these exact implementations share the verified pixel identity.
    if implementation in {
        "0a0f627c36953d86e9625d7a8d6b3260b4e38555d2ecba230e69dfcac12f3cc0",  # T01
        "3823ad91dd18d907043423345bc76b7b5a0b5fca1c9849a8e31d941581ba0e72",  # browse P1
    }:
        implementation = "cea87ae320751d40cadb3ebf1bd1faa8ada9b4bc1da9f852241581e30733964e"
    return checksum([1, source_digest, fmt, edge, max_pixels, size, converter, implementation])


@contextmanager
def _access(root):
    with directory_guard(root.parent):
        root.mkdir(exist_ok=True)
    with directory_guard(root):
        lock = root / ".cache.lock"
        if has_link(lock):
            raise OSError("Unsafe external decode cache lock")
        with FileLock(str(lock), timeout=1):
            yield


def _read(path, key):
    if has_link(path):
        return None
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_nlink != 1 or info.st_size > MAX_BYTES:
                return None
            line = stream.readline(MAX_HEADER)
            meta = json.loads(line)
            image = stream.read(MAX_BYTES - len(line) + 1)
    except (FileNotFoundError, ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(meta, dict):
        return None
    size = meta.get("size")
    if (not isinstance(size, list) or len(size) != 2 or not all(type(n) is int and n > 0 for n in size)
            or len(line) + len(image) > MAX_BYTES or meta.get("key") != key
            or not image.startswith(b"\x89PNG\r\n\x1a\n")
            or meta.get("sha256") != hashlib.sha256(image).hexdigest()):
        return None
    return image, tuple(size)


def _write(root, path, key, result):
    image, size = result
    header = json.dumps({"key": key, "size": size, "sha256": hashlib.sha256(image).hexdigest()}).encode() + b"\n"
    required = len(header) + len(image)
    if required > MAX_BYTES or has_link(path):
        return
    entries = []
    used = 0
    for entry in root.iterdir():
        if OWNED_TEMPORARY.fullmatch(entry.name):
            info = entry.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not has_link(entry):
                entry.unlink()
            else:
                return
            continue
        if not OWNED.fullmatch(entry.name):
            continue
        info = entry.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not has_link(entry):
            used += info.st_size
            entries.append((info.st_mtime_ns, entry, info.st_size))
    if path.exists():
        old = next((row for row in entries if row[1] == path), None)
        if old is None:
            return
        path.unlink()
        entries.remove(old)
        used -= old[2]
    for _, entry, size in sorted(entries):
        if used + required <= MAX_BYTES:
            break
        entry.unlink()
        used -= size
    temporary = root / (key + "." + uid() + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(header)
            stream.write(image)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def decode_model_image(decode, raw, fmt, edge, max_pixels, known_size, source_digest):
    root = ACTIVE.get()
    if root is None:
        return decode(raw, fmt, edge, max_pixels, known_size)
    try:
        key = _make_key(decode, source_digest(raw), fmt, edge, max_pixels, known_size)
    except (OSError, ValueError):
        key = None
    if key is None:
        return decode(raw, fmt, edge, max_pixels, known_size)
    path = root / (key + ".raster")
    try:
        with _access(root):
            cached = _read(path, key)
        if cached is not None:
            return cached
    except (OSError, ValueError, Timeout, PVIError):
        return decode(raw, fmt, edge, max_pixels, known_size)

    # Large PSD conversions may overlap between the two model processes. Lock
    # a bounded set of stripes, independent of the short cache inventory lock.
    with ExitStack() as stack:
        try:
            if fmt == "PSD":
                stripe = root / (".psd-" + key[:2] + ".lock")
                stack.enter_context(directory_guard(root))
                if has_link(stripe):
                    raise OSError("Unsafe external decode stripe lock")
                stack.enter_context(FileLock(str(stripe), timeout=90))
                with _access(root):
                    cached = _read(path, key)
                if cached is not None:
                    return cached
        except (OSError, ValueError, Timeout, PVIError):
            stack.close()
            return decode(raw, fmt, edge, max_pixels, known_size)
        result = decode(raw, fmt, edge, max_pixels, known_size)
        try:
            with _access(root):
                if _read(path, key) is None:
                    _write(root, path, key, result)
        except (OSError, ValueError, Timeout, PVIError):
            pass
        return result
