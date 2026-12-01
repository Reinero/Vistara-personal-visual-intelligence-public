"""Ephemeral, purpose-bound navigation envelopes. No durable selection authority."""

import base64
import hashlib
import hmac
import json
import secrets
import time

from pvi_core.kernel.tag_types import canonical, require
from pvi_core.kernel.types import PVIError


MAX_CATALOG_OFFSET = 2_000_000
FILM_WINDOW_SIZE = 8


def clamped_page_offset(requested, total, limit):
    return min(requested, max(0, (total - 1) // limit * limit))


def target_position(position, count, action):
    return {
        "OPEN": position,
        "REFRESH": position,
        "NEXT": min(count - 1, position + 1),
        "PREVIOUS": max(0, position - 1),
        "FIRST": 0,
        "LAST": count - 1,
    }[action]


def film_window(count, position):
    start = max(0, min(position - 3, count - FILM_WINDOW_SIZE))
    return start, min(FILM_WINDOW_SIZE, count - start)


def film_neighbors(ids, position, total, start):
    local = position - start
    return {
        "prev": ids[local - 1] if local else None,
        "next": ids[local + 1] if local + 1 < len(ids) else None,
        "position": position,
        "total_count": total,
        "filmstrip": ids,
        "filmstrip_start": start,
    }


class NavigationTokens:
    def __init__(self):
        self.key = secrets.token_bytes(32)
        self.api_epoch = secrets.token_hex(16)

    def seal(self, purpose, value):
        raw = canonical(value | {"purpose": purpose, "api_epoch": self.api_epoch}).encode()
        payload = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        return payload + "." + hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()

    def open(self, token, purpose):
        try:
            require(isinstance(token, str) and len(token) <= 16384, "NAVIGATION_CONTEXT_INVALID", status=403)
            payload, signature = token.split(".")
            expected = hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()
            require(hmac.compare_digest(signature, expected), "NAVIGATION_CONTEXT_INVALID", status=403)
            value = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            require(
                value["purpose"] == purpose and value["api_epoch"] == self.api_epoch,
                "NAVIGATION_CONTEXT_INVALID",
                status=403,
            )
            require(time.time() < value["expires_at"], "NAVIGATION_STALE", "导航已过期，请刷新")
            return value
        except (ValueError, KeyError, TypeError) as exc:
            raise PVIError("NAVIGATION_CONTEXT_INVALID", "导航凭据无效", 403) from exc
