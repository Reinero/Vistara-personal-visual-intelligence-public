"""Durable, bounded-page source input persisted outside the SQLite writer WAL."""

import hashlib
import json
import os
import re
import shutil
import struct
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from pvi_core.kernel.source_publication_input import PAGE_BYTES, encode_page, prepare_input
from pvi_core.kernel.tag_types import canonical, require
from pvi_core.platform.file_safety import directory_guard, has_link

ROOT = "indexes/source-inputs"
ARTIFACT = re.compile(r"indexes/source-inputs/[a-f0-9]{32}\.pages")
FRAME = struct.Struct("<I")
MIN_ARTIFACT_ASSETS = 250_000
MAX_INLINE_BYTES = 64 * 1024**2
DISK_RESERVE = 8 * 1024**3


def reference(raw):
    ref, digest = json.loads(raw)
    require(isinstance(ref, str) and ARTIFACT.fullmatch(ref) and isinstance(digest, str)
            and re.fullmatch(r"[a-f0-9]{64}", digest), "TAG_ARTIFACT_INVALID")
    return ref, digest


def stamp(root, raw):
    ref, _ = reference(raw)
    path = root / ref
    require(not has_link(path) and path.is_file(), "TAG_ARTIFACT_INVALID")
    stat = path.stat()
    require(stat.st_nlink == 1, "TAG_ARTIFACT_INVALID")
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def prepare(root, frozen):
    if frozen["build_version"] != "source-publication-v1":
        payload, digest, pages = prepare_input(frozen)
        return payload, digest, pages, None
    directory = root / ROOT
    use_file = len(frozen["assets"]) >= MIN_ARTIFACT_ASSETS
    inline = []
    inline_bytes = 0
    stream = staged = None
    sha = hashlib.sha256()
    with ExitStack() as resources:
        def write(data):
            require(shutil.disk_usage(directory).free >= DISK_RESERVE + len(data), "DISK_FULL")
            frame = FRAME.pack(len(data))
            stream.write(frame)
            stream.write(data)
            sha.update(frame)
            sha.update(data)

        def add(page):
            nonlocal inline_bytes, stream, staged
            data = page.encode("utf-8")
            if stream is None:
                if not use_file and inline_bytes + len(data) <= MAX_INLINE_BYTES:
                    inline.append(page)
                    inline_bytes += len(data)
                    return
                staging = root / "staging"
                require(not has_link(directory) and not has_link(staging), "TAG_ARTIFACT_INVALID")
                directory.mkdir(parents=True, exist_ok=True)
                staging.mkdir(exist_ok=True)
                resources.enter_context(directory_guard(directory))
                resources.enter_context(directory_guard(staging))
                work = resources.enter_context(TemporaryDirectory(prefix="source-input-", dir=staging))
                staged = Path(work) / "input.pages"
                stream = resources.enter_context(staged.open("xb"))
                for earlier in inline:
                    write(earlier.encode("utf-8"))
                inline.clear()
            write(data)

        payload, digest, _ = prepare_input(frozen, append_page=add)
        if stream is None:
            return payload, digest, [encode_page(page) for page in inline], None
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        ref = f"{ROOT}/{uuid4().hex}.pages"
        staged.replace(root / ref)
    return payload, digest, [], canonical([ref, sha.hexdigest()])


def read_pages(root, raw):
    ref, digest = reference(raw)
    before = stamp(root, raw)
    sha = hashlib.sha256()
    ordinal = 0
    with (root / ref).open("rb") as stream:
        while frame := stream.read(FRAME.size):
            require(len(frame) == FRAME.size, "TAG_ARTIFACT_INVALID")
            (size,) = FRAME.unpack(frame)
            require(0 < size <= PAGE_BYTES, "TAG_ARTIFACT_INVALID")
            data = stream.read(size)
            require(len(data) == size, "TAG_ARTIFACT_INVALID")
            sha.update(frame)
            sha.update(data)
            yield ordinal, data.decode("utf-8")
            ordinal += 1
    require(sha.hexdigest() == digest and stamp(root, raw) == before, "TAG_ARTIFACT_INVALID")
