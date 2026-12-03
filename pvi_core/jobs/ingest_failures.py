"""Stable categories shared by collection failure receipts and scoped retry."""

from typing import Literal

from sqlalchemy import bindparam, text

GROUPS = {
    "limit": ("FILE_TOO_LARGE", "PIXEL_LIMIT_EXCEEDED"),
    "format": ("ANIMATED_IMAGE_UNSUPPORTED", "UNSUPPORTED_FILE", "UNSUPPORTED_FORMAT",
               "RASTER_DECODER_UNAVAILABLE"),
    "decode": ("IMAGE_DECODE_FAILED", "RASTER_DECODE_TIMEOUT"),
}
KNOWN_CODES = tuple(code for codes in GROUPS.values() for code in codes)
FailureGroup = Literal["limit", "format", "decode", "other"]


def failure_query(sql, group, *, alias="", tail=""):
    operator = "NOT IN" if group == "other" else "IN"
    condition = f"coalesce({alias}error_code,'') {operator} :codes"
    return text(sql + condition + tail).bindparams(
        bindparam("codes", value=GROUPS.get(group, KNOWN_CODES), expanding=True),
    )
