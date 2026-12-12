"""Immutable, per-original detection results independent of a job's scratch files."""

import base64
import hashlib
import io
import json
import math
import os
import struct
import tempfile
from pathlib import Path
from uuid import UUID

from PIL import Image

from pvi_core.platform.file_safety import directory_guard, has_link

from .capacity import check_staging


def recipe(weights):
    # Change this version when preprocessing, thresholds, or crop semantics change.
    return hashlib.sha256(json.dumps(["ccip-detect-v1", weights], sort_keys=True).encode()).hexdigest()


def validate(asset, digest, record, crops, dimensions):
    if record["digest"] != digest or len(crops) != len(record["faces"]):
        raise ValueError("Detection identity mismatch")
    vectors = base64.b64decode(record["vectors"], validate=True)
    if len(vectors) != 3072 * len(crops) or hashlib.sha256(vectors).hexdigest() != record["vector_hash"]:
        raise ValueError("Invalid embedding block")
    for index, (face, crop) in enumerate(zip(record["faces"], crops, strict=True)):
        if face["asset"] != asset or face["id"] != f"{asset}-{index + 1}":
            raise ValueError("Invalid detection member")
        x, y, right, bottom = face["box"]
        if not (0 <= x < right <= dimensions[0] and 0 <= y < bottom <= dimensions[1]):
            raise ValueError("Invalid detection bounds")
        norm = math.hypot(*struct.unpack_from("<768f", vectors, index * 3072))
        if not math.isfinite(norm) or not norm:
            raise ValueError("Invalid embedding")
        with Image.open(io.BytesIO(crop)) as image:
            if image.format != "JPEG" or max(image.size) > 184:
                raise ValueError("Invalid portrait")
            image.load()
    return record["faces"], vectors


def location(root, version, asset, digest):
    if str(UUID(asset)) != asset:
        raise ValueError("Invalid asset ID")
    key = hashlib.sha256(f"{version}/{asset}/{digest}".encode()).hexdigest()
    return Path(root) / "people-receipts" / key[:2] / (key + ".json")


def save(root, version, asset, record, crops, dimensions):
    validate(asset, record["digest"], record, crops, dimensions)
    path = location(root, version, asset, record["digest"])
    payload = json.dumps(
        [version, asset, record, [base64.b64encode(x).decode() for x in crops]], separators=(",", ":")
    ).encode()
    if has_link(path.parent.parent) or has_link(path.parent):
        raise ValueError("Unsafe receipt directory")
    path.parent.mkdir(parents=True, exist_ok=True)
    with directory_guard(path.parent):
        check_staging(path.parent, len(payload) + 65)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(hashlib.sha256(payload).hexdigest().encode() + b"\n" + payload)
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            # A stale writer may finish first, but it cannot replace a successor's result.
            try:
                os.link(temp, path)
            except FileExistsError:
                if has_link(path):
                    raise ValueError("Unsafe receipt")
                header, _, existing = path.read_bytes().partition(b"\n")
                if hashlib.sha256(existing).hexdigest().encode() != header:
                    # Repaired content is published only after the full validation above.
                    os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def restore(root, version, asset, digest, dimensions, folder):
    path = location(root, version, asset, digest)
    if not path.is_file() or has_link(path):
        return None
    try:
        header, payload = path.read_bytes().split(b"\n", 1)
        if hashlib.sha256(payload).hexdigest().encode() != header:
            return None
        stored_version, stored_asset, record, images = json.loads(payload)
        if (stored_version, stored_asset) != (version, asset):
            return None
        crops = [base64.b64decode(item, validate=True) for item in images]
        faces, vectors = validate(asset, digest, record, crops, dimensions)
    except (ValueError, TypeError, OSError, KeyError, Image.DecompressionBombError):
        return None
    for face, crop in zip(faces, crops, strict=True):
        (folder / (face["id"] + ".jpg")).write_bytes(crop)
    return faces, vectors
