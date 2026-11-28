"""Exact UTC microsecond input to SQLite signed nanoseconds, without floats."""

from datetime import datetime, timezone


def utc_nanoseconds(value):
    if value.tzinfo is None:
        raise ValueError("timezone required")
    try:
        delta = value.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    except OverflowError as exc:
        raise ValueError("date exceeds supported file timestamp range") from exc
    result = (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000
    if not -(2**63) <= result < 2**63:
        raise ValueError("date exceeds supported file timestamp range")
    return result


def iso_utc_nanoseconds(value):
    try:
        return utc_nanoseconds(datetime.fromisoformat(value))
    except (TypeError, ValueError):
        return None
