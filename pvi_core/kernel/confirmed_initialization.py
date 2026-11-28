"""Versioned, pure validation for confirmed-only initialization guards."""

from pvi_core.kernel.tag_types import checksum, require

VERSION = "source-publication-v2"
CONTEXT = {
    "store_id",
    "catalog_revision",
    "taxonomy_revision",
    "source_registry_revision",
    "activation_revision",
    "active_source_set_id",
    "legacy_profile_id",
    "expected_projection_id",
    "capability_revision",
}
FROZEN = {
    "build_version",
    "source_set_id",
    "definition",
    "members",
    "sources",
    "assets",
    "concepts",
    "corrections",
    "prediction_revision",
    "catalog_revision",
    "taxonomy_revision",
    "source_registry_revision",
    "activation_revision",
    "expected_projection_id",
    "previous_source_set_id",
    "activate",
    "deactivate",
    "required",
    "confirm_partial",
    "initialization_guard",
}


def validate_guard(body):
    code = "INIT_CONTEXT_INVALID"
    require(
        isinstance(body, dict)
        and set(body) == {"initialization_schema_version", "mode", "expected_context", "context_checksum"},
        code,
    )
    require(
        type(body["initialization_schema_version"]) is int
        and body["initialization_schema_version"] == 1
        and body["mode"] == "CONFIRMED_ONLY",
        code,
    )
    ctx = body["expected_context"]
    require(isinstance(ctx, dict) and set(ctx) == CONTEXT, code)
    require(isinstance(ctx["store_id"], str) and bool(ctx["store_id"]), code)
    for k in CONTEXT - {"store_id", "active_source_set_id", "legacy_profile_id", "expected_projection_id"}:
        require(type(ctx[k]) is int and ctx[k] >= 0, code)
    for k in ("active_source_set_id", "legacy_profile_id", "expected_projection_id"):
        require(ctx[k] is None or isinstance(ctx[k], str) and bool(ctx[k]), code)
    require(body["context_checksum"] == checksum(ctx), code)
    return ctx


def validate_input(f):
    require(
        isinstance(f, dict)
        and isinstance(f.get("build_version"), str)
        and f.get("build_version") in {"source-publication-v1", VERSION},
        "HANDLER_UNAVAILABLE",
    )
    if f["build_version"] != VERSION:
        return f
    require(set(f) == FROZEN, "TAG_ARTIFACT_INVALID")
    ctx = validate_guard(f["initialization_guard"])
    require(ctx["active_source_set_id"] is None and ctx["legacy_profile_id"] is None, "TAG_ARTIFACT_INVALID")
    require(
        f["source_set_id"] is None
        and f["previous_source_set_id"] is None
        and f["definition"] is None
        and f["members"] == []
        and f["sources"] == [],
        "TAG_ARTIFACT_INVALID",
    )
    require(
        f["activate"] is False and f["deactivate"] is False and f["confirm_partial"] is True,
        "TAG_ARTIFACT_INVALID",
    )
    for k in (
        "catalog_revision",
        "taxonomy_revision",
        "source_registry_revision",
        "activation_revision",
        "expected_projection_id",
    ):
        require(type(f[k]) is type(ctx[k]) and f[k] == ctx[k], "TAG_ARTIFACT_INVALID")
    require(
        all(isinstance(f[k], list) for k in ("assets", "concepts", "corrections", "required"))
        and f["required"] == f["assets"],
        "TAG_ARTIFACT_INVALID",
    )
    require(type(f["prediction_revision"]) is int and f["prediction_revision"] >= 0, "TAG_ARTIFACT_INVALID")
    for asset in f["assets"]:
        require(
            isinstance(asset, dict) and set(asset) == {"asset_id", "sha256", "imported_at", "hidden"},
            "TAG_ARTIFACT_INVALID",
        )
        require(
            isinstance(asset["asset_id"], str)
            and bool(asset["asset_id"])
            and isinstance(asset["sha256"], str)
            and len(asset["sha256"]) == 64
            and all(c in "0123456789abcdef" for c in asset["sha256"]),
            "TAG_ARTIFACT_INVALID",
        )
    require(
        len(f["assets"]) <= 100000 and len({a["asset_id"] for a in f["assets"]}) == len(f["assets"]),
        "TAG_ARTIFACT_INVALID",
    )
    return f
