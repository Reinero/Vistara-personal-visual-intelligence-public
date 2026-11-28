"""Bounded HTTP reads also verify framing; a valid JSON prefix is not a full reply."""

from http.client import HTTPException, IncompleteRead


def read_bounded(response, limit):
    raw = response.read(limit + 1)
    if len(raw) > limit:
        return raw  # caller retains its existing size-limit error classification
    length = (getattr(response, "headers", None) or {}).get("Content-Length")
    if length is not None:
        try:
            expected = int(length)
        except (ValueError, TypeError) as exc:
            raise HTTPException("Invalid response length") from exc
        if expected < 0:
            raise HTTPException("Invalid response length")
        if len(raw) != expected:
            raise IncompleteRead(raw, max(0, expected - len(raw)))
    return raw
