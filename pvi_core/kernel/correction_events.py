"""Pure versioned correction validation shared by runtime and offline maintenance."""

import json

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError


def event_scope(e):
    try:
        target = json.loads(e["target_key"])
        require(
            isinstance(target, dict)
            and set(target) in ({"concept_id"}, {"namespace", "raw_category", "raw_tag"})
            and all(isinstance(v, str) and v for v in target.values()),
            "CORRECTION_HISTORY_INVALID",
        )
    except (TypeError, ValueError, KeyError) as exc:
        raise PVIError("CORRECTION_HISTORY_INVALID", "纠错目标损坏", 409) from exc
    legacy = "GLOBAL" if set(target) == {"concept_id"} else "LEGACY_NAMESPACE"
    if "scope_key" not in e:
        return legacy
    version = e.get("event_format_version")
    declared, sid = e.get("scope"), e.get("model_source_id")
    expected = "SOURCE:" + sid if declared == "SOURCE" and isinstance(sid, str) and sid else legacy
    require(
        type(version) is int
        and version in {1, 2}
        and e["scope_key"] == expected
        and (
            declared == "SOURCE"
            and version == 2
            and isinstance(sid, str)
            and bool(sid)
            or declared == legacy
            and sid is None
        )
        and not (version == 2 and declared == "LEGACY_NAMESPACE"),
        "CORRECTION_HISTORY_INVALID",
    )
    return expected


def validate_ledger(events):
    """Validate each scope's contiguous CAS sequence and independent lane stack."""
    groups = {}
    try:
        for e in events:
            key = (e["asset_id"], event_scope(e), e["target_key"])
            require(type(e["revision"]) is int and e["revision"] >= 1, "CORRECTION_HISTORY_INVALID")
            groups.setdefault(key, []).append(e)
        for (_, scope, _), rows in groups.items():
            stacks = {"confirmed": [], "suppression": []}
            for revision, e in enumerate(sorted(rows, key=lambda r: r["revision"]), 1):
                require(e["revision"] == revision and e["lane"] in stacks, "CORRECTION_HISTORY_INVALID")
                stack = stacks[e["lane"]]
                if e["action"] == "RETRACT":
                    require(stack and stack[-1] == e["target_event_id"], "CORRECTION_HISTORY_INVALID")
                    stack.pop()
                else:
                    require(
                        e["action"] in {"ADD_CONFIRMED", "SUPPRESS_PREDICTION"}
                        and e["target_event_id"] is None,
                        "CORRECTION_HISTORY_INVALID",
                    )
                    lane = "confirmed" if e["action"] == "ADD_CONFIRMED" else "suppression"
                    require(
                        e["lane"] == lane and (lane != "confirmed" or scope == "GLOBAL"),
                        "CORRECTION_HISTORY_INVALID",
                    )
                    stack.append(e["event_id"])
    except (KeyError, ValueError, TypeError) as exc:
        raise PVIError("CORRECTION_HISTORY_INVALID", "纠错记录结构损坏", 409) from exc
