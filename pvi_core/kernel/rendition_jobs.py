"""Persistent display-cache task contract; independent of ephemeral media tickets."""

from pvi_core.kernel.tag_types import checksum, require

KIND = "assets.rendition_prepare"
VERSION = "asset-rendition-v1"
BACKFILL_VERSION = "asset-rendition-backfill-v1"
LEGACY_CODEC = "MIN_PNG_WEBP_LOSSLESS_JPEG90_444_OPAQUE"
FAST_FIT_CODEC = "MIN_PNG_WEBP_LOSSLESS_M0_IF_PNG_GT_3JPEG90_444"


def compatible_recipe(frozen, current):
    return frozen == current or (
        current["codec"] == FAST_FIT_CODEC and frozen == (current | {"codec": LEGACY_CODEC})
    )


def validate_payload(value):
    if isinstance(value, dict) and value.get("input_version") == BACKFILL_VERSION:
        require(
            set(value)
            == {
                "payload_version",
                "input_version",
                "store_id",
                "selection_id",
                "snapshot_checksum",
                "recipe_id",
                "recipe",
                "recipe_hash",
            },
            "RENDITION_TASK_INVALID",
        )
        require(
            type(value["payload_version"]) is int
            and value["payload_version"] == 1
            and all(
                isinstance(value[k], str) and value[k]
                for k in ("store_id", "selection_id", "snapshot_checksum")
            ),
            "RENDITION_TASK_INVALID",
        )
        require(
            len(value["snapshot_checksum"]) == 64
            and all(c in "0123456789abcdef" for c in value["snapshot_checksum"])
            and value["recipe_id"] in {"fit1600", "fit2560"},
            "RENDITION_TASK_INVALID",
        )
        validate_recipe(value)
        return value
    require(
        isinstance(value, dict)
        and set(value)
        == {
            "payload_version",
            "input_version",
            "store_id",
            "asset_id",
            "asset_sha256",
            "file",
            "recipe_id",
            "recipe",
            "recipe_hash",
        },
        "RENDITION_TASK_INVALID",
    )
    require(
        type(value["payload_version"]) is int
        and value["payload_version"] == 1
        and value["input_version"] == VERSION
        and value["recipe_id"] in {"fit1600", "fit2560"},
        "RENDITION_TASK_INVALID",
    )
    require(
        all(isinstance(value[k], str) and value[k] for k in ("store_id", "asset_id", "asset_sha256")),
        "RENDITION_TASK_INVALID",
    )
    sha = value["asset_sha256"]
    require(len(sha) == 64 and all(c in "0123456789abcdef" for c in sha), "RENDITION_TASK_INVALID")
    item = value["file"]
    require(
        isinstance(item, dict)
        and set(item) == {"asset_id", "file_id", "file_revision", "library_id", "library_revision"},
        "RENDITION_TASK_INVALID",
    )
    require(
        item["asset_id"] == value["asset_id"]
        and all(isinstance(item[k], str) and item[k] for k in ("asset_id", "file_id", "library_id"))
        and all(type(item[k]) is int and item[k] >= 1 for k in ("file_revision", "library_revision")),
        "RENDITION_TASK_INVALID",
    )
    validate_recipe(value)
    return value


def validate_recipe(value):
    require(
        isinstance(value["recipe"], dict)
        and checksum(value["recipe"]) == value["recipe_hash"]
        and value["recipe"].get("name") == value["recipe_id"],
        "RENDITION_TASK_INVALID",
    )
    r = value["recipe"]
    require(
        set(r)
        == {
            "version",
            "name",
            "edge",
            "orientation",
            "color",
            "alpha",
            "resize",
            "codec",
            "pillow",
            "webp",
            "jpeg",
            "zlib",
            "lcms",
        }
        and r["version"] == "display-rendition-v1"
        and type(r["edge"]) is int
        and r["edge"] == {"fit1600": 1600, "fit2560": 2560}[value["recipe_id"]]
        and r["orientation"] == "TRANSPOSE"
        and r["color"] == "ICC_TO_SRGB_OR_ASSUME_SRGB"
        and r["alpha"] == "PRESERVE"
        and r["resize"] == "LANCZOS_NO_UPSCALE"
        and (r["codec"] == LEGACY_CODEC or (r["name"] == "fit1600" and r["codec"] == FAST_FIT_CODEC))
        and isinstance(r["pillow"], str)
        and bool(r["pillow"])
        and all(r[k] is None or isinstance(r[k], str) for k in ("webp", "jpeg", "zlib", "lcms")),
        "RENDITION_TASK_INVALID",
    )
    return value
