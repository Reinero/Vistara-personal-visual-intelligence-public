"""Immutable fixed-selection format, shared by runtime and backup validators."""

import math

from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import PVIError

MAX_TARGETS = 10000
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
SELECTION_KIND = "assets.selection_prepare"


def validate_snapshot(data, selection_id, input_data, input_hash):
    try:
        if input_data.get("selection_schema_version") == 2:
            from pvi_core.kernel.member_selection import validate_member_snapshot

            return validate_member_snapshot(data, selection_id, input_data, input_hash)
        require(isinstance(selection_id, str) and 0 < len(selection_id) <= 128, "SELECTION_CORRUPT")
        require(
            isinstance(data, dict)
            and set(data)
            == {
                "format_version",
                "selection_id",
                "input_checksum",
                "query_checksum",
                "items",
                "ready_at",
                "expires_at",
            },
            "SELECTION_CORRUPT",
        )
        require(
            type(data["format_version"]) is int
            and data["format_version"] == 1
            and data["selection_id"] == selection_id
            and data["input_checksum"] == input_hash
            and checksum(input_data) == input_hash
            and data["query_checksum"] == checksum(input_data["query"]),
            "SELECTION_CORRUPT",
        )
        require(
            all(
                type(data[k]) in (float, int) and math.isfinite(data[k]) and data[k] > 0
                for k in ("ready_at", "expires_at")
            )
            and data["expires_at"] == data["ready_at"] + 3600,
            "SELECTION_CORRUPT",
        )
        items = data["items"]
        require(isinstance(items, list) and 0 < len(items) <= MAX_TARGETS, "SELECTION_CORRUPT")
        ids = set()
        files = set()
        for item in items:
            require(
                isinstance(item, dict)
                and set(item)
                == {
                    "asset_id",
                    "sha256",
                    "file_id",
                    "file_revision",
                    "library_id",
                    "library_revision",
                    "organization_revision",
                    "organization_event_id",
                },
                "SELECTION_CORRUPT",
            )
            require(
                all(
                    isinstance(item[k], str) and 0 < len(item[k]) <= 128
                    for k in ("asset_id", "file_id", "library_id")
                ),
                "SELECTION_CORRUPT",
            )
            require(
                isinstance(item["sha256"], str)
                and len(item["sha256"]) == 64
                and all(c in "0123456789abcdef" for c in item["sha256"]),
                "SELECTION_CORRUPT",
            )
            require(
                all(
                    type(item[k]) is int and item[k] >= (0 if k == "organization_revision" else 1)
                    for k in ("file_revision", "library_revision", "organization_revision")
                ),
                "SELECTION_CORRUPT",
            )
            require(
                (item["organization_revision"] == 0 and item["organization_event_id"] is None)
                or (
                    item["organization_revision"] > 0
                    and isinstance(item["organization_event_id"], str)
                    and item["organization_event_id"]
                ),
                "SELECTION_CORRUPT",
            )
            require(item["asset_id"] not in ids, "SELECTION_CORRUPT")
            require(item["file_id"] not in files, "SELECTION_CORRUPT")
            ids.add(item["asset_id"])
            files.add(item["file_id"])
        if input_data["scope"] != "ALL_MATCHING":
            require(ids == set(input_data["asset_ids"]), "SELECTION_CORRUPT")
        if input_data["scope"] == "CURRENT_PAGE":
            require([i["asset_id"] for i in items] == input_data["asset_ids"], "SELECTION_CORRUPT")
        require(len(canonical(data).encode()) <= MAX_SNAPSHOT_BYTES, "SELECTION_CORRUPT")
        return data
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        raise PVIError("SELECTION_CORRUPT", "固定选择快照损坏，请恢复有效备份", 409) from exc
