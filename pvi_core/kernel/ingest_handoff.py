"""Version-one persistent source context; strict identity and revision types."""

from pvi_core.kernel.tag_types import require


def validate_handoff_status(value):
    require(
        value["state"]
        in {"WAITING", "QUEUED", "RUNNING", "PUBLISHING", "SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}
        and value["publication_state"]
        in {"NOT_REQUESTED", "PENDING", "CURRENT", "PARTIAL_COVERAGE", "STALE_CONTEXT", "FAILED"}
        and (
            value["target_watermark"] is None
            or (type(value["target_watermark"]) is int and value["target_watermark"] >= 0)
        ),
        "HANDOFF_CORRUPT",
    )


def validate_source_context(value):
    require(
        isinstance(value, dict)
        and set(value) - {"review_sources"}
        == {
            "mode",
            "source_set_id",
            "activation_revision",
            "source_registry_revision",
            "legacy_profile_id",
            "members",
        },
        "HANDOFF_CORRUPT",
    )
    require(
        value["mode"] in {"SOURCE_SET", "LEGACY_SINGLETON"}
        and isinstance(value["source_set_id"], str)
        and value["source_set_id"]
        and all(
            type(value[k]) is int and value[k] >= 0
            for k in ("activation_revision", "source_registry_revision")
        ),
        "HANDOFF_CORRUPT",
    )
    members = value["members"]
    require(isinstance(members, list) and 1 <= len(members) <= 2, "HANDOFF_CORRUPT")
    require(
        all(
            isinstance(m, dict)
            and set(m) == {"source_id", "profile_id", "fingerprint"}
            and all(isinstance(v, str) and v for v in m.values())
            for m in members
        ),
        "HANDOFF_CORRUPT",
    )
    require(
        len({m["source_id"] for m in members}) == len(members)
        and len({m["profile_id"] for m in members}) == len(members),
        "HANDOFF_CORRUPT",
    )
    if "review_sources" in value:
        ids = value["review_sources"]
        require(
            value["mode"] == "SOURCE_SET"
            and isinstance(ids, list)
            and 1 <= len(ids) <= len(members)
            and all(isinstance(i, str) for i in ids)
            and ids == sorted(set(ids))
            and set(ids) <= {m["source_id"] for m in members},
            "HANDOFF_CORRUPT",
        )
    require(
        (value["mode"] == "SOURCE_SET" and value["legacy_profile_id"] is None)
        or (
            value["mode"] == "LEGACY_SINGLETON"
            and len(members) == 1
            and value["legacy_profile_id"] == members[0]["profile_id"]
        ),
        "HANDOFF_CORRUPT",
    )
    return value


def requested_members(context):
    return [
        m
        for m in context["members"]
        if "review_sources" not in context or m["source_id"] in context["review_sources"]
    ]
