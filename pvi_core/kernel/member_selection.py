"""Version-two removal-only immutable member selections."""

import math

from pvi_core.kernel.fixed_selection import MAX_SNAPSHOT_BYTES, MAX_TARGETS
from pvi_core.kernel.tag_types import canonical, checksum, require


def validate_member_snapshot(data, selection_id, source, digest):
    code = "SELECTION_CORRUPT"
    require(
        isinstance(data, dict)
        and set(data)
        == {
            "format_version",
            "selection_id",
            "input_checksum",
            "purpose",
            "album_id",
            "album_revision",
            "items",
            "ready_at",
            "expires_at",
        },
        code,
    )
    require(
        type(data["format_version"]) is int
        and data["format_version"] == 2
        and data["selection_id"] == selection_id
        and data["input_checksum"] == digest == checksum(source),
        code,
    )
    require(
        data["purpose"] == source["purpose"] == "MEMBER_REMOVE"
        and data["album_id"] == source["album_id"]
        and type(data["album_revision"]) is int
        and data["album_revision"] == source["expected_album_revision"],
        code,
    )
    require(
        all(
            type(data[k]) in (int, float) and math.isfinite(data[k]) and data[k] > 0
            for k in ("ready_at", "expires_at")
        )
        and data["expires_at"] == data["ready_at"] + 3600,
        code,
    )
    require(isinstance(data["items"], list) and 0 < len(data["items"]) <= MAX_TARGETS, code)
    seen = set()
    previous = -1
    for item in data["items"]:
        require(isinstance(item, dict) and set(item) == {"ordinal", "asset_id", "sha256"}, code)
        require(
            isinstance(item["asset_id"], str)
            and 0 < len(item["asset_id"]) <= 128
            and item["asset_id"] not in seen,
            code,
        )
        require(type(item["ordinal"]) is int and previous < item["ordinal"] < 2**63, code)
        require(
            isinstance(item["sha256"], str)
            and len(item["sha256"]) == 64
            and all(c in "0123456789abcdef" for c in item["sha256"]),
            code,
        )
        previous = item["ordinal"]
        seen.add(item["asset_id"])
    if source["scope"] != "ALL_MEMBERS":
        require(seen == set(source["asset_ids"]), code)
    if source["scope"] == "CURRENT_PAGE":
        require([i["asset_id"] for i in data["items"]] == source["asset_ids"], code)
    require(len(canonical(data).encode()) <= MAX_SNAPSHOT_BYTES, code)
    return data
