import hashlib
import json

from pvi_core.kernel.types import PVIError


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def checksum(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def require(ok, code, message="自动标签输入或状态不符合要求", status=409):
    if not ok:
        raise PVIError(code, message, status)


def checked(raw, expected, expected_type=dict):
    try:
        value = json.loads(raw)
        require(isinstance(value, expected_type) and checksum(value) == expected, "TAG_ARTIFACT_INVALID")
        return value
    except (ValueError, TypeError) as e:
        raise PVIError("TAG_ARTIFACT_INVALID", "标签工件损坏", 409) from e
