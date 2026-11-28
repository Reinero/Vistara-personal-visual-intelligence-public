"""Lightweight identity contract for exact CPU model inputs, including batch axis.

PixAI evidence describes float32 before the existing device/dtype conversion.
No array, model runtime, filesystem or browser rendition dependency belongs here.
"""

from pvi_core.kernel.tag_types import checksum, require

EVIDENCE_FIELDS = {
    "format_version",
    "asset_sha256",
    "model_fingerprint",
    "preprocess_fingerprint",
    "cache_key",
    "input_sha256",
    "dtype",
    "layout",
    "shape",
}


def validate_evidence(value, asset_sha256, model_fingerprint, manifest):
    code = "MODEL_INPUT_EVIDENCE_INVALID"
    require(isinstance(value, dict) and set(value) == EVIDENCE_FIELDS, code)
    require(type(value["format_version"]) is int and value["format_version"] == 1, code)
    for key in ("asset_sha256", "model_fingerprint", "preprocess_fingerprint", "cache_key", "input_sha256"):
        digest = value[key]
        require(
            isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest),
            code,
        )
    require(value["asset_sha256"] == asset_sha256 and value["model_fingerprint"] == model_fingerprint, code)
    preprocess = manifest.get("preprocess") if isinstance(manifest, dict) else None
    require(isinstance(preprocess, dict), code)
    size, layout = preprocess.get("size"), preprocess.get("layout")
    require(type(size) is int and 32 <= size <= 2048 and layout in ("NCHW", "NHWC"), code)
    expected = [1, 3, size, size] if layout == "NCHW" else [1, size, size, 3]
    require(
        value["dtype"] == "<f4"
        and value["layout"] == layout
        and isinstance(value["shape"], list)
        and all(type(n) is int for n in value["shape"])
        and value["shape"] == expected,
        code,
    )
    require(
        value["cache_key"]
        == checksum(
            {
                key: value[key]
                for key in (
                    "asset_sha256",
                    "model_fingerprint",
                    "preprocess_fingerprint",
                    "dtype",
                    "layout",
                    "shape",
                )
            }
        ),
        code,
    )
    return value
