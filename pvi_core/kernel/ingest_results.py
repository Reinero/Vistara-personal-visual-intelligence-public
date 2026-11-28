"""Validation of immutable scoped-import result snapshots."""

from pvi_core.kernel.tag_types import checked, require


def validate_decode_limits(value):
    require(
        isinstance(value, dict)
        and set(value) == {"max_bytes", "max_pixels", "thumbnail_size"}
        and all(type(v) is int and v > 0 for v in value.values())
        and 64 <= value["thumbnail_size"] <= 2048,
        "EXECUTION_RECORD_INVALID",
        "范围导入的冻结解码配置损坏",
    )
    return value


def validate_result(row, batch, attempt, manifest):
    data = checked(row["data_json"], row["checksum"])
    require(row["result_id"] == row["checksum"] and data["format_version"] == 1, "RESULT_MANIFEST_CORRUPT")
    require(
        data["batch_id"] == row["batch_id"] == batch["batch_id"]
        and data["attempt_id"] == row["attempt_id"] == attempt["attempt_id"]
        and attempt["batch_id"] == batch["batch_id"]
        and data["input_hash"] == batch["input_manifest_hash"],
        "RESULT_MANIFEST_CORRUPT",
    )
    source = {item["manifest_item_id"]: item for item in manifest["items"]}
    seen, counts, assets = set(), {"succeeded": 0, "failed": 0}, set()
    for item in data["items"]:
        identity = item["item_id"]
        require(
            identity in source and identity not in seen and item["batch_id"] == batch["batch_id"],
            "RESULT_MANIFEST_CORRUPT",
        )
        seen.add(identity)
        require(item["state"] in {"SUCCEEDED", "FAILED"}, "RESULT_MANIFEST_CORRUPT")
        counts[item["state"].lower()] += 1
        if item["state"] == "SUCCEEDED":
            require(
                item["asset_id"]
                and item["file_id"]
                and item["sha256"] == source[identity]["sha256"]
                and item["error_code"] is None,
                "RESULT_MANIFEST_CORRUPT",
            )
            assets.add(item["asset_id"])
        else:
            require(item["error_code"] and item["asset_id"] is None, "RESULT_MANIFEST_CORRUPT")
    counts["unique_assets"] = len(assets)
    require(data["counts"] == counts and data["total_paths"] == len(source), "RESULT_MANIFEST_CORRUPT")
    require(data["state"] in {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}, "RESULT_MANIFEST_CORRUPT")
    if data["state"] == "PARTIAL":
        require(counts["succeeded"] > 0, "RESULT_MANIFEST_CORRUPT")
    if data["state"] in {"FAILED", "CANCELLED"}:
        require(counts["succeeded"] == 0, "RESULT_MANIFEST_CORRUPT")
    if data["state"] == "SUCCEEDED":
        require(
            counts["succeeded"] == len(source) and not counts["failed"] and not data["error_code"],
            "RESULT_MANIFEST_CORRUPT",
        )
    return data
