"""Offline manifest validation shared by runtime and backup, without filesystem discovery."""

import hashlib

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError

MAX_MANIFEST_BYTES = 64 * 1024 * 1024


def manifest_limit(row):
    value = row["limits"]["max_manifest_bytes"]
    require(type(value) is int and 0 <= value <= MAX_MANIFEST_BYTES, "MANIFEST_CORRUPT")
    return value


def file_identity(value):
    return (
        isinstance(value, dict)
        and set(value) == {"device", "inode"}
        and all(type(v) is int and v >= 0 for v in value.values())
    )


def validate_manifest(data, row):
    try:
        return _validate_manifest(data, row)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise PVIError("MANIFEST_CORRUPT", "Invalid scope manifest structure", 409) from exc


def _validate_manifest(data, row):
    require(isinstance(data, dict) and data.get("format_version") == 1, "MANIFEST_CORRUPT")
    require(checksum(data) == row["manifest_hash"], "MANIFEST_CORRUPT")
    for key in ("preparation_id", "library_id", "library_revision", "root_identity", "selection", "limits"):
        require(data.get(key) == row[key], "MANIFEST_CORRUPT")
    manifest_limit(row)
    require(file_identity(data["root_identity"]), "MANIFEST_CORRUPT")
    for name in ("max_files", "max_directories", "max_depth", "max_total_bytes", "max_seconds", "max_bytes"):
        require(type(row["limits"][name]) is int and row["limits"][name] >= 0, "MANIFEST_CORRUPT")
    items = data.get("items")
    require(isinstance(items, list) and len(items) <= row["limits"]["max_files"], "MANIFEST_CORRUPT")
    keys = []
    for item in items:
        require(isinstance(item, dict), "MANIFEST_CORRUPT")
        require(
            file_identity(item.get("file_identity")) and type(item.get("mtime_ns")) is int, "MANIFEST_CORRUPT"
        )
        path = item["relative_path"]
        require(
            isinstance(path, str)
            and path
            and not any(c in path for c in ("\\", ":", "\x00"))
            and all(p not in {"", ".", ".."} for p in path.split("/")),
            "MANIFEST_CORRUPT",
        )
        key = item["path_key"]
        require(
            key in {path, path.lower()}
            and item["manifest_item_id"] == hashlib.sha256(key.encode()).hexdigest(),
            "MANIFEST_CORRUPT",
        )
        require(
            type(item["size"]) is int
            and 0 <= item["size"] <= row["limits"]["max_bytes"]
            and isinstance(item["sha256"], str)
            and len(item["sha256"]) == 64
            and all(c in "0123456789abcdef" for c in item["sha256"]),
            "MANIFEST_CORRUPT",
        )
        require(item["state"] == "HASHED_PENDING_DECODE", "MANIFEST_CORRUPT")
        keys.append(key)
    require(keys == sorted(set(keys)) and data["counts"]["hashed"] == len(items), "MANIFEST_CORRUPT")
    counts = data["counts"]
    for name in ("enumerated", "directories", "candidates", "hashed", "read_bytes", "excluded", "errors"):
        require(type(counts[name]) is int and counts[name] >= 0, "MANIFEST_CORRUPT")
    require(
        isinstance(counts["skipped_by_reason"], dict)
        and all(type(v) is int and v >= 0 for v in counts["skipped_by_reason"].values()),
        "MANIFEST_CORRUPT",
    )
    require(
        counts["candidates"] == counts["hashed"] == len(items)
        and counts["enumerated"] == counts["hashed"] + counts["excluded"]
        and counts["enumerated"] <= row["limits"]["max_files"]
        and counts["directories"] <= row["limits"]["max_directories"]
        and all(type(i.get("hash_reused", False)) is bool for i in items)
        and counts.get("reused", 0) == sum(i.get("hash_reused", False) for i in items)
        and counts.get("originals_read", len(items)) == len(items) - counts.get("reused", 0)
        and counts["read_bytes"] == sum(i["size"] for i in items if not i.get("hash_reused"))
        and counts["read_bytes"] <= row["limits"]["max_total_bytes"]
        and counts["errors"] == 0
        and sum(counts["skipped_by_reason"].values()) == counts["excluded"],
        "MANIFEST_CORRUPT",
    )
    return data
