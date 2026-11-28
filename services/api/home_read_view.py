"""One bounded SQLite read view for the local Home during catalog imports."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from threading import Lock, Timer
from time import monotonic
from uuid import uuid4

from sqlalchemy import text

from pvi_core.kernel.tag_types import require


@dataclass
class PinnedRead:
    identity: str
    catalog: int
    guard: dict
    transaction: object
    context: object
    timer: Timer
    expires_at: float


class HomeReadView:
    lifetime = 90

    def __init__(self, store):
        self.store = store
        self.lock = Lock()
        self.snapshot = None

    def _watermarks(self, tx):
        rows = dict(tx.connection.execute(text("""
            SELECT name,value FROM revisions WHERE name IN
            ('catalog','catalog_append','asset_user','taxonomy','capability',
             'tag_aliases','source_registry','prediction')
        """)).all())
        catalog = rows["catalog"]
        rows["catalog"] -= rows.pop("catalog_append", 0)
        return catalog, rows

    def _importing(self, tx):
        return bool(tx.connection.execute(text("""
            SELECT EXISTS(SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING')
              AND kind='workflows.library_ingest'
              AND json_extract(payload_json,'$.catalog_only')=1)
        """)).scalar_one())

    def _release(self):
        if self.snapshot:
            snapshot = self.snapshot
            self.snapshot = None
            snapshot.timer.cancel()
            snapshot.context.__exit__(None, None, None)

    def close(self):
        with self.lock:
            self._release()

    def _expire(self, identity):
        with self.lock:
            if self.snapshot and self.snapshot.identity == identity:
                self._release()

    @contextmanager
    def open(self, expected=None):
        with ExitStack() as resources:
            with self.lock:
                live = resources.enter_context(self.store.read())
                if self._importing(live):
                    _, guard = self._watermarks(live)
                    resources.close()
                    with self._pinned(expected, guard) as result:
                        yield result
                    return
                self._release()
            catalog, guard = self._watermarks(live)
            label = "live:" + str(catalog) + ":" + ":".join(str(guard[key]) for key in sorted(guard))
            require(not expected or expected == label, "HOME_VIEW_STALE")
            yield live, {"version": label, "catalog_revision": catalog, "updating": False}
        with self.store.read() as current:
            require(self._watermarks(current)[1] == guard,
                    "HOME_VIEW_STALE" if expected else "QUERY_CONTEXT_CHANGED")

    @contextmanager
    def _pinned(self, expected, guard):
        if self.snapshot and (self.snapshot.guard != guard or self.snapshot.expires_at <= monotonic()):
            self._release()
        if not self.snapshot:
            require(not expected, "HOME_VIEW_STALE")
            context = self.store.read()
            tx = context.__enter__()
            try:
                catalog, guard = self._watermarks(tx)
            except BaseException:
                context.__exit__(None, None, None)
                raise
            identity = str(uuid4())
            timer = Timer(self.lifetime, self._expire, (identity,))
            timer.daemon = True
            self.snapshot = PinnedRead(identity, catalog, guard, tx, context, timer, monotonic() + self.lifetime)
            timer.start()
        snapshot = self.snapshot
        require(not expected or expected == snapshot.identity, "HOME_VIEW_STALE")
        yield snapshot.transaction, {
            "version": snapshot.identity, "catalog_revision": snapshot.catalog, "updating": True,
        }
        # Recheck access-changing watermarks against current data before
        # allowing a page from the pinned transaction to leave the API.
        with self.store.read() as current:
            _, current_guard = self._watermarks(current)
        if current_guard != snapshot.guard or snapshot.expires_at <= monotonic():
            self._release()
            require(False, "HOME_VIEW_STALE" if expected else "QUERY_CONTEXT_CHANGED")
