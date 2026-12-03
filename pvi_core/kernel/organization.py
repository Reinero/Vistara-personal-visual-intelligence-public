"""Asset organization event validation; no image, model, or filesystem access."""

from pvi_core.kernel.tag_types import checked, require
from pvi_core.kernel.types import PVIError


def _read_event(row):
    value = checked(row["data_json"], row["checksum"])
    fields = {
        "format_version",
        "event_id",
        "asset_id",
        "revision",
        "previous_event_id",
        "kind",
        "favorite",
        "note",
        "created_at",
    }
    require(isinstance(value, dict), "ORGANIZATION_CORRUPT")
    version = value.get("format_version")
    require(type(version) is int and version in {1, 2}, "ORGANIZATION_CORRUPT")
    if version == 2:
        fields.add("rating")
        rating = value.get("rating")
        require(rating is None or type(rating) is int and 1 <= rating <= 5, "ORGANIZATION_CORRUPT")
    require(
        set(value) == fields,
        "ORGANIZATION_CORRUPT",
    )
    require(
        type(value["favorite"]) is bool
        and isinstance(value["note"], str)
        and len(value["note"]) <= 4000
        and isinstance(value["kind"], str)
        and value["kind"] in {"SET", "UNDO"}
        and type(value["revision"]) is int
        and value["revision"] > 0
        and isinstance(value["created_at"], str)
        and value["created_at"],
        "ORGANIZATION_CORRUPT",
    )
    require(
        all(value[k] == row[k] for k in ("event_id", "asset_id", "revision", "previous_event_id")),
        "ORGANIZATION_CORRUPT",
    )
    return value


def read_event(row):
    try:
        return _read_event(row)
    except (PVIError, ValueError, TypeError, KeyError) as exc:
        raise PVIError("ORGANIZATION_CORRUPT", "收藏备注历史损坏，请恢复有效备份", 409) from exc


def iter_history(rows):
    # Callers stream rows ordered by asset_id/revision (or one asset by revision).
    # Retain just two states for UNDO, never all private note bodies.
    seen, asset, count, last, before = set(), None, 0, None, None
    for row in rows:
        event = read_event(row)
        if event["asset_id"] != asset:
            require(event["asset_id"] not in seen, "ORGANIZATION_CORRUPT")
            seen.add(event["asset_id"])
            asset, count, last, before = event["asset_id"], 0, None, None
        require(
            event["revision"] == count + 1
            and event["previous_event_id"] == (last["event_id"] if last else None),
            "ORGANIZATION_CORRUPT",
        )
        if event["kind"] == "UNDO":
            require(last is not None, "ORGANIZATION_CORRUPT")
            previous = before or {"favorite": False, "note": ""}
            require(
                all(event.get(k) == previous.get(k) for k in ("favorite", "note", "rating"))
                and ("rating" in event) == ("rating" in previous),
                "ORGANIZATION_CORRUPT",
            )
        before, last, count = last, event, count + 1
        yield row, event


def validate_history(rows):
    last = None
    for _, last in iter_history(rows):
        pass
    return last
