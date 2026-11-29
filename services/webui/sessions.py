"""Process-local browser credentials for a single Core epoch."""
import secrets
import time
from threading import Lock

from pvi_core.kernel.types import PVIError


class BrowserSessions:
    TICKET_TTL = 30
    SESSION_TTL = 24 * 60 * 60
    LIMIT = 256

    def __init__(self):
        self._lock = Lock()
        self._tickets = {}
        self._sessions = {}

    def issue(self):
        with self._lock:
            now = time.monotonic()
            self._tickets = {key: end for key, end in self._tickets.items() if end > now}
            if len(self._tickets) >= self.LIMIT:
                raise PVIError("UI_TICKET_LIMIT", "启动请求过多，请稍后重试。", 429)
            ticket = secrets.token_urlsafe(32)
            self._tickets[ticket] = now + self.TICKET_TTL
            return ticket

    def exchange(self, ticket):
        with self._lock:
            now = time.monotonic()
            if self._tickets.pop(ticket, 0) <= now:
                return None
            self._sessions = {key: end for key, end in self._sessions.items() if end > now}
            if len(self._sessions) >= self.LIMIT:
                self._sessions.pop(next(iter(self._sessions)))
            session = secrets.token_urlsafe(32)
            self._sessions[session] = now + self.SESSION_TTL
            return session

    def valid(self, session):
        with self._lock:
            return self._sessions.get(session, 0) > time.monotonic()
