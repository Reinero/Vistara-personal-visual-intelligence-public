"""Bounded, read-only metadata parsing. No exiftool, eval or network access."""

import hashlib
import io
import xml.etree.ElementTree as ET

from PIL import Image, IptcImagePlugin

from pvi_core.assets.adapters.files import has_link
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError

MAX_BYTES = 1024 * 1024


def xmp_tags(raw):
    require(len(raw) <= MAX_BYTES, "METADATA_TOO_LARGE")
    try:
        text = raw.decode("utf-8-sig")
        require("<!DOCTYPE" not in text.upper() and "<!ENTITY" not in text.upper(), "UNSAFE_METADATA")
        root = ET.fromstring(text)
        result = []
        for subject in root.iter("{http://purl.org/dc/elements/1.1/}subject"):
            result.extend(
                n.text or "" for n in subject.iter("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li")
            )
        return result
    except (ValueError, UnicodeError, ET.ParseError) as e:
        raise PVIError("INVALID_METADATA", "XMP格式无效", 409) from e


def read_legacy(raw, path, root, formats):
    tags = []
    payload = []
    with Image.open(io.BytesIO(raw)) as image:
        if "XMP" in formats:
            embedded = image.info.get("xmp") or image.info.get("XML:com.adobe.xmp")
            if embedded:
                b = embedded.encode("utf-8") if isinstance(embedded, str) else embedded
                tags.extend(xmp_tags(b))
                payload.append({"kind": "embedded-xmp", "raw": b.decode("utf-8-sig")})
        if "IPTC" in formats:
            data = IptcImagePlugin.getiptcinfo(image) or {}
            values = data.get((2, 25), [])
            if isinstance(values, bytes):
                values = [values]
            require(sum(len(v) for v in values) <= MAX_BYTES, "METADATA_TOO_LARGE")
            try:
                keywords = [v.decode("utf-8") if isinstance(v, bytes) else str(v) for v in values]
            except UnicodeError as e:
                raise PVIError("INVALID_METADATA", "IPTC编码不是UTF-8，未猜测转换", 409) from e
            tags.extend(keywords)
            payload.append({"kind": "iptc", "values": keywords})
    side = None
    if "XMP" in formats:
        full_side = path.with_name(path.name + ".xmp")
        candidate = full_side if full_side.exists() or full_side.is_symlink() else path.with_suffix(".xmp")
        if candidate.exists() or candidate.is_symlink():
            side = candidate
    if side is not None:
        require(not has_link(side) and side.resolve().is_relative_to(root.resolve()), "PATH_OUTSIDE_LIBRARY")
        # Windows registered roots are case-insensitive: bounded sibling probes avoid
        # a directory scan for every image in a large batch.
        if side != full_side:
            matches = [
                path.with_suffix(ext)
                for ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp")
                if path.with_suffix(ext).exists()
            ]
            require(len(matches) == 1, "AMBIGUOUS_SIDECAR")
        with side.open("rb") as stream:
            before = __import__("os").fstat(stream.fileno())
            b = stream.read(MAX_BYTES + 1)
            after = __import__("os").fstat(stream.fileno())
        require(
            (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns),
            "PREDICTION_INPUT_CHANGED",
        )
        tags.extend(xmp_tags(b))
        payload.append(
            {"kind": "sidecar-xmp", "sha256": hashlib.sha256(b).hexdigest(), "raw": b.decode("utf-8-sig")}
        )
    require(
        len(tags) <= 2000 and all(isinstance(t, str) and len(t) <= 512 for t in tags), "METADATA_TOO_LARGE"
    )
    return payload, [t for t in tags if t.strip()]


def replay_payload(payload):
    require(isinstance(payload, list) and len(payload) <= 3, "INVALID_METADATA")
    tags = []
    for source in payload:
        require(isinstance(source, dict), "INVALID_METADATA")
        if source.get("kind") in {"embedded-xmp", "sidecar-xmp"}:
            require(isinstance(source.get("raw"), str), "INVALID_METADATA")
            tags.extend(xmp_tags(source["raw"].encode("utf-8")))
        elif source.get("kind") == "iptc":
            values = source.get("values")
            require(isinstance(values, list) and all(isinstance(v, str) for v in values), "INVALID_METADATA")
            tags.extend(values)
        else:
            require(False, "INVALID_METADATA")
    require(len(tags) <= 2000 and all(len(t) <= 512 for t in tags), "METADATA_TOO_LARGE")
    return {t for t in tags if t.strip()}
