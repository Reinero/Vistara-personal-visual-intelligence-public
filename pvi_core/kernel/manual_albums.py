"""Manual album history; v2 compact MOVE retains v1 reader compatibility."""

from bisect import bisect_right

from pvi_core.kernel.manual_order import ManualOrder
from pvi_core.kernel.tag_types import canonical, checked, require
from pvi_core.kernel.types import PVIError

CODE = "MANUAL_ALBUM_CORRUPT"
MAX_MEMBERS = 10000
MAX_ORDINAL = 2**63 - 1
BASE = {"format_version", "event_id", "album_id", "revision", "previous_event_id", "kind", "created_at"}
MOVE_V2 = {"asset_id", "before_asset_id", "old_ordinal", "old_target_ordinal", "action"}
EXTRA = {
    "CREATE": {"name"},
    "RENAME": {"old_name", "new_name"},
    "ARCHIVE": {"old_state", "new_state"},
    "RESTORE": {"old_state", "new_state"},
    "ADD": {"asset_id", "sha256", "old_ordinal", "new_ordinal", "member_batch_id", "attempt_id"},
    "REMOVE": {"asset_id", "sha256", "old_ordinal", "new_ordinal", "member_batch_id", "attempt_id"},
    "MOVE": {"before", "after"},
}


def identity(value):
    return isinstance(value, str) and 0 < len(value) <= 128


def name_valid(value):
    return isinstance(value, str) and value == value.strip() and 1 <= len(value) <= 100


def sha_valid(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def ordinal(value):
    return type(value) is int and 0 <= value <= MAX_ORDINAL


def read_event(row):
    try:
        data = checked(row["data_json"], row["checksum"])
        require(isinstance(data, dict) and isinstance(data.get("kind"), str) and data["kind"] in EXTRA, CODE)
        version = data.get("format_version")
        require(type(version) is int and (version == 1 or (version == 2 and data["kind"] == "MOVE")), CODE)
        require(set(data) == BASE | (MOVE_V2 if version == 2 else EXTRA[data["kind"]]), CODE)
        require(
            type(data["format_version"]) is int
            and data["format_version"] in (1, 2)
            and type(data["revision"]) is int
            and data["revision"] >= 1,
            CODE,
        )
        require(
            all(identity(data[k]) for k in ("event_id", "album_id"))
            and (data["previous_event_id"] is None or identity(data["previous_event_id"])),
            CODE,
        )
        require(isinstance(data["created_at"], str) and data["created_at"], CODE)
        require(
            all(data[k] == row[k] for k in ("event_id", "album_id", "revision", "previous_event_id", "kind")),
            CODE,
        )
        require(len(canonical(data).encode()) <= 16 * 1024**2, CODE)
        if version == 2:
            require(data["action"] in ("MOVE", "NORMALIZE"), CODE)
            if data["action"] == "NORMALIZE":
                require(
                    all(
                        data[k] is None
                        for k in ("asset_id", "before_asset_id", "old_ordinal", "old_target_ordinal")
                    ),
                    CODE,
                )
            else:
                require(identity(data["asset_id"]) and ordinal(data["old_ordinal"]), CODE)
                require(
                    (data["before_asset_id"] is None and data["old_target_ordinal"] is None)
                    or (identity(data["before_asset_id"]) and ordinal(data["old_target_ordinal"])),
                    CODE,
                )
        elif data["kind"] == "CREATE":
            require(name_valid(data["name"]), CODE)
        elif data["kind"] == "RENAME":
            require(name_valid(data["old_name"]) and name_valid(data["new_name"]), CODE)
        elif data["kind"] in {"ADD", "REMOVE"}:
            require(
                all(identity(data[k]) for k in ("asset_id", "member_batch_id", "attempt_id"))
                and sha_valid(data["sha256"]),
                CODE,
            )
            require(
                data["old_ordinal"] is None if data["kind"] == "ADD" else ordinal(data["old_ordinal"]), CODE
            )
            require(
                ordinal(data["new_ordinal"]) if data["kind"] == "ADD" else data["new_ordinal"] is None, CODE
            )
        return data
    except (PVIError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise PVIError(CODE, "手动相册事件损坏，请恢复有效备份", 409) from exc


def ordered(members):
    return [
        {"asset_id": aid, "ordinal": item["ordinal"]}
        for aid, item in sorted(members.items(), key=lambda pair: pair[1]["ordinal"])
    ]


def move_order(members, event):
    """Derive and validate the complete order from a verified parent state."""
    before = ordered(members)
    ids = [item["asset_id"] for item in before]
    if event["format_version"] == 1:
        after = event["after"]
        require(
            isinstance(event["before"], list) and isinstance(after, list) and event["before"] == before, CODE
        )
        require(len(after) == len(members) and after != before, CODE)
        for sequence in (event["before"], after):
            require(
                all(
                    isinstance(item, dict)
                    and set(item) == {"asset_id", "ordinal"}
                    and identity(item["asset_id"])
                    and ordinal(item["ordinal"])
                    for item in sequence
                ),
                CODE,
            )
        require(
            {item["asset_id"] for item in after} == set(members)
            and [item["ordinal"] for item in after] == list(range(len(members))),
            CODE,
        )
        return [item["asset_id"] for item in after]
    if event["action"] == "NORMALIZE":
        require(before and before[-1]["ordinal"] == MAX_ORDINAL, CODE)
        return ids
    moving, target = event["asset_id"], event["before_asset_id"]
    require(moving in members and members[moving]["ordinal"] == event["old_ordinal"], CODE)
    require(
        target is None or (target in members and members[target]["ordinal"] == event["old_target_ordinal"]),
        CODE,
    )
    require(moving != target, CODE)
    after = [asset for asset in ids if asset != moving]
    after.insert(len(after) if target is None else after.index(target), moving)
    require(after != ids, CODE)
    return after


def replay(rows):
    album = None
    members, events, membership, states = {}, {}, {}, []
    last = None
    member_counts = []
    order = ManualOrder()
    added_at = {}
    last_move = None
    for row in rows:
        e = read_event(row)
        require(
            e["revision"] == len(events) + 1
            and e["previous_event_id"] == (last["event_id"] if last else None),
            CODE,
        )
        require(e["event_id"] not in events, CODE)
        if album is None:
            require(e["kind"] == "CREATE" and e["revision"] == 1, CODE)
            album = {
                "album_id": e["album_id"],
                "name": e["name"],
                "state": "ACTIVE",
                "created_at": e["created_at"],
            }
            states.append((1, "ACTIVE"))
        else:
            require(e["album_id"] == album["album_id"] and e["kind"] != "CREATE", CODE)
            kind = e["kind"]
            require(album["state"] == "ACTIVE" or kind == "RESTORE", CODE)
            if kind == "RENAME":
                require(e["old_name"] == album["name"] and e["new_name"] != album["name"], CODE)
                album["name"] = e["new_name"]
            elif kind in {"ARCHIVE", "RESTORE"}:
                expected = ("ACTIVE", "ARCHIVED") if kind == "ARCHIVE" else ("ARCHIVED", "ACTIVE")
                require((e["old_state"], e["new_state"]) == expected and album["state"] == expected[0], CODE)
                album["state"] = expected[1]
                states.append((e["revision"], expected[1]))
            elif kind == "ADD":
                require(e["asset_id"] not in members and len(members) < MAX_MEMBERS, CODE)
                order.append(e["asset_id"], e["new_ordinal"])
                added_at[e["asset_id"]] = e["revision"]
                members[e["asset_id"]] = {
                    "asset_id": e["asset_id"],
                    "sha256": e["sha256"],
                    "ordinal": e["new_ordinal"],
                    "last_event_id": e["event_id"],
                }
                membership.setdefault(e["asset_id"], []).append((e["revision"], True))
            elif kind == "REMOVE":
                old = members.get(e["asset_id"])
                require(old and old["sha256"] == e["sha256"], CODE)
                order.remove(e["asset_id"], e["old_ordinal"])
                del members[e["asset_id"]]
                del added_at[e["asset_id"]]
                membership.setdefault(e["asset_id"], []).append((e["revision"], False))
            elif kind == "MOVE":
                if e["format_version"] == 1:
                    current_members = {
                        asset: members[asset] | {"ordinal": number} for asset, number in order.items()
                    }
                    order.replace_dense(move_order(current_members, e))
                elif e["action"] == "NORMALIZE":
                    order.normalize()
                else:
                    order.move(e["asset_id"], e["before_asset_id"], e["old_ordinal"], e["old_target_ordinal"])
                # A MOVE affects every member present at that event. An ADD
                # after it keeps its own event until a later MOVE. Materialize
                # this identity once, after every prefix event was validated.
                last_move = e
        member_counts.append(len(members))
        events[e["revision"]] = e
        album.update(revision=e["revision"], updated_at=e["created_at"])
        last = e
    require(album is not None, CODE)
    for asset, number in order.items():
        members[asset]["ordinal"] = number
        if last_move and added_at[asset] < last_move["revision"]:
            members[asset]["last_event_id"] = last_move["event_id"]
    return {
        "album": album,
        "members": members,
        "events": events,
        "membership": membership,
        "states": states,
        "member_counts": member_counts,
    }


def member_at(history, asset_id, revision):
    entries = history["membership"].get(asset_id, [])
    index = bisect_right([r for r, _ in entries], revision) - 1
    return index >= 0 and entries[index][1]


def state_at(history, revision):
    index = bisect_right([r for r, _ in history["states"]], revision) - 1
    require(index >= 0, CODE)
    return history["states"][index][1]
