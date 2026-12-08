"""Storage envelope for paged source-set build inputs."""

import hashlib
import zlib

from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import PVIError

PAGE_BYTES = 1024**2
PAGE_ROWS = 1024
MARKER = "source_input_pages_v1"
PAGE_CODEC = "source-input-page-zlib-v1"
_PAGE_PREFIX = b"PVIZ1"


def encode_page(payload):
    raw = payload.encode("utf8")
    encoded = _PAGE_PREFIX + zlib.compress(raw, level=3)
    return encoded if len(encoded) < len(raw) else payload


def decode_page(payload):
    if not isinstance(payload, bytes):
        require(isinstance(payload, str) and len(payload.encode("utf8")) <= PAGE_BYTES, "TAG_ARTIFACT_INVALID")
        return payload
    require(payload.startswith(_PAGE_PREFIX) and len(payload) <= PAGE_BYTES, "TAG_ARTIFACT_INVALID")
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(payload[len(_PAGE_PREFIX):], PAGE_BYTES + 1)
        require(len(raw) <= PAGE_BYTES and decoder.eof and not decoder.unused_data, "TAG_ARTIFACT_INVALID")
        return raw.decode("utf8")
    except (zlib.error, UnicodeError) as exc:
        raise PVIError("TAG_ARTIFACT_INVALID", "冻结输入页解码失败", 409) from exc


def _hash(payload):
    return hashlib.sha256(payload.encode("utf8")).hexdigest()


def _sections(frozen):
    return [
        *((frozen, key) for key in ("assets", "required", "corrections")),
        *((source, key) for source in frozen["sources"] for key in ("assignments", "outputs")),
        *((frozen["manual_review"], key) for key in ("assets","targets","assignments")
          if frozen.get("paged_manual_review")),
    ]


def _copy(frozen):
    return {**frozen, "sources": [dict(source) for source in frozen["sources"]],
            **({"manual_review":dict(frozen["manual_review"])} if frozen.get("paged_manual_review") else {})}


def _pages(rows):
    block = []
    size = 2
    for row in rows:
        encoded = canonical(row)
        length = len(encoded.encode("utf8"))
        require(length + 2 <= PAGE_BYTES, "PUBLICATION_INPUT_TOO_LARGE", status=413)
        if block and (len(block) == PAGE_ROWS or size + length + 1 > PAGE_BYTES):
            yield "[" + ",".join(block) + "]"
            block, size = [], 2
        size += length + bool(block)
        block.append(encoded)
    if block:
        yield "[" + ",".join(block) + "]"


def prepare_input(frozen, *, append_page=None):
    """Keep small and confirmed-initialization inputs in the historical format."""
    require(MARKER not in frozen, "TAG_ARTIFACT_INVALID")
    if frozen["build_version"] != "source-publication-v1":
        payload = canonical(frozen)
        return payload, _hash(payload), []
    sections = _sections(frozen)
    if sum(len(obj[key]) for obj, key in sections) <= PAGE_ROWS:
        payload = canonical(frozen)
        if len(payload.encode("utf8")) <= PAGE_BYTES:
            return payload, _hash(payload), []
    header = _copy(frozen)
    pages, manifest = [], []
    for obj, key in _sections(header):
        rows = obj.pop(key)
        digests = []
        for page in _pages(rows):
            digests.append(_hash(page))
            if append_page is None:
                pages.append(page)
            else:
                append_page(page)
        manifest.append({"rows": len(rows), "digests": digests})
    header[MARKER] = manifest
    payload = canonical(header)
    return payload, _hash(payload), pages


def read_input(header, stored_pages, *, expected=None, materialize=True):
    """Authenticate each page in ordinal order, optionally comparing an existing input."""
    if MARKER not in header:
        require(expected is None or checksum(header) == checksum(expected), "TAG_ARTIFACT_INVALID")
        return header
    require(header["build_version"] == "source-publication-v1", "TAG_ARTIFACT_INVALID")
    frozen = _copy(header)
    manifest = frozen.pop(MARKER)
    sections = _sections(frozen)
    require(isinstance(manifest, list) and len(manifest) == len(sections), "TAG_ARTIFACT_INVALID")
    expected_sections = ()
    if expected is not None:
        expected_header = _copy(expected)
        expected_sections = [obj.pop(key) for obj, key in _sections(expected_header)]
        require(checksum(expected_header) == checksum(frozen), "TAG_ARTIFACT_INVALID")
    stored_pages = iter(stored_pages)
    ordinal = 0
    for index, ((obj, key), section) in enumerate(zip(sections, manifest, strict=True)):
        require(key not in obj and isinstance(section, dict), "TAG_ARTIFACT_INVALID")
        digests, count = section.get("digests"), section.get("rows")
        require(isinstance(digests, list) and type(count) is int and count >= 0, "TAG_ARTIFACT_INVALID")
        rows = []
        offset = 0
        for digest in digests:
            entry = next(stored_pages, None)
            require(entry is not None and entry[0] == ordinal, "TAG_ARTIFACT_INVALID")
            if len(entry) == 3 and entry[2] is not None:
                require(entry[2] == digest, "TAG_ARTIFACT_INVALID")
            payload = decode_page(entry[1])
            page = checked(payload, digest, list)
            if obj is frozen.get("manual_review") and key in {"assignments", "targets"}:
                width = 3 if key == "assignments" else 2
                valid_rows = all(isinstance(item, list) and len(item) == width
                                 and all(isinstance(value, str) and value for value in item) for item in page)
            else:
                valid_rows = all(isinstance(item, dict) for item in page)
            require(
                0 < len(page) <= PAGE_ROWS and valid_rows,
                "TAG_ARTIFACT_INVALID",
            )
            end = offset + len(page)
            require(end <= count, "TAG_ARTIFACT_INVALID")
            if expected is not None:
                require(digest == checksum(expected_sections[index][offset:end]), "TAG_ARTIFACT_INVALID")
            elif materialize:
                rows.extend(page)
            offset = end
            ordinal += 1
        require(offset == count, "TAG_ARTIFACT_INVALID")
        if expected is not None:
            require(count == len(expected_sections[index]), "TAG_ARTIFACT_INVALID")
        elif materialize:
            obj[key] = rows
    require(next(stored_pages, None) is None, "TAG_ARTIFACT_INVALID")
    if expected is not None:
        return expected
    return frozen if materialize else header
