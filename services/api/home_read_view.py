"""Bounded SQLite read views for the local Home during catalog imports."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from threading import Lock, Timer
from time import monotonic
from uuid import uuid4

from sqlalchemy import text

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError


class HomeViewChanged(PVIError):
    def __init__(self, expected, old, current):
        super().__init__("HOME_VIEW_STALE" if expected else "QUERY_CONTEXT_CHANGED",
                         "自动标签输入或状态不符合要求", 409)
        changed = {key for key in old.keys() | current.keys() if old.get(key) != current.get(key)}
        self.retry_first_page = bool(changed) and changed <= {"catalog", "taxonomy"}


@dataclass
class PinnedRead:
    identity: str
    catalog: int
    guard: dict
    transaction: object
    context: object
    timer: Timer
    expires_at: float
    warming: bool
    library: str | None


class HomeReadView:
    lifetime = 90

    def __init__(self, store, *, prefix=""):
        self.store = store
        self.prefix = prefix
        self.lock = Lock()
        self.snapshot = None

    def _watermarks(self, tx):
        rows = dict(tx.connection.execute(text("""
            SELECT name,value FROM revisions WHERE name IN
            ('catalog','catalog_append','asset_user','taxonomy','capability',
             'tag_aliases','source_registry')
        """)).all())
        # Prediction workers stage observations before publication. Home reads the
        # committed projection, so only changes to that view or its integrity revoke it.
        rows["tag_integrity"] = tx.connection.execute(
            text("SELECT revision FROM tag_read_integrity WHERE singleton=1")
        ).scalar_one()
        rows["people_index"] = tx.connection.execute(text("SELECT revision FROM people_index")).scalar_one()
        rows["people_edits"] = tx.connection.execute(text("SELECT COALESCE(MAX(rev),0) FROM people_edits")).scalar_one()
        catalog = rows["catalog"]

        rows["catalog"] -= rows.pop("catalog_append", 0)
        return catalog, rows

    def _importing(self, tx, library=None):
        return bool(tx.connection.execute(text("""
            SELECT EXISTS(SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING')
              AND kind='workflows.library_ingest'
              AND (:library IS NULL OR library_id=:library)
              AND json_extract(payload_json,'$.catalog_only')=1)
        """), {"library": library}).scalar_one())

    def _warming(self, tx, library):
        if library is None:
            return tx.connection.execute(text(
                "SELECT count(*) FROM (SELECT 1 FROM assets LIMIT 42)"
            )).scalar_one() < 42
        return tx.connection.execute(text("""
            SELECT count(*) FROM (
                SELECT DISTINCT f.asset_id
                FROM asset_files f JOIN assets a USING(asset_id) JOIN asset_visibility v USING(asset_id)
                WHERE f.library_id=:library AND f.status='AVAILABLE' AND a.retired_at IS NULL AND v.hidden=0
                LIMIT 42
            )
        """), {"library": library}).scalar_one() < 42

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
    def open(self, expected=None, *, bootstrap=False, library=None):
        with ExitStack() as resources:
            with self.lock:
                live = resources.enter_context(self.store.read())
                if expected and library is None and self.snapshot:
                    library = self.snapshot.library
                if self._importing(live, library):
                    catalog, guard = self._watermarks(live)
                    if bootstrap and not expected and self.snapshot and self.snapshot.warming:
                        if self.snapshot.catalog != catalog:
                            self._release()
                    warming = bootstrap and self._warming(live, library)
                    resources.close()
                    with self._pinned(expected, guard, warming, library) as result:
                        yield result
                    return
                self._release()
            catalog, guard = self._watermarks(live)
            label = "live:" + str(catalog) + ":" + ":".join(str(guard[key]) for key in sorted(guard))
            require(not expected or expected == label, "HOME_VIEW_STALE")
            yield live, {"version": label, "catalog_revision": catalog, "updating": False}
        with self.store.read() as current:
            current_guard = self._watermarks(current)[1]
        if current_guard != guard:
            raise HomeViewChanged(expected, guard, current_guard)

    @contextmanager
    def _pinned(self, expected, guard, warming, library):
        if expected and self.snapshot:
            require(self.snapshot.library == library, "HOME_VIEW_STALE")
        if self.snapshot and (self.snapshot.guard != guard or self.snapshot.expires_at <= monotonic()
                              or self.snapshot.library != library):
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
            identity = self.prefix + str(uuid4())
            timer = Timer(self.lifetime, self._expire, (identity,))
            timer.daemon = True
            self.snapshot = PinnedRead(
                identity, catalog, guard, tx, context, timer, monotonic() + self.lifetime, warming, library
            )
            timer.start()
        snapshot = self.snapshot
        require(not expected or expected == snapshot.identity, "HOME_VIEW_STALE")
        yield snapshot.transaction, {
            "version": snapshot.identity, "catalog_revision": snapshot.catalog, "updating": True, "warming": snapshot.warming,
        }
        # Recheck access-changing watermarks against current data before
        # allowing a page from the pinned transaction to leave the API.
        with self.store.read() as current:
            _, current_guard = self._watermarks(current)
        if current_guard != snapshot.guard or snapshot.expires_at <= monotonic():
            self._release()
            raise HomeViewChanged(expected, snapshot.guard, current_guard)


class HomeReadViews:
    """Keep ordinary browsing pinned while a selected incoming collection warms up."""

    def __init__(self, store):
        self.regular = HomeReadView(store)
        self.incoming = HomeReadView(store, prefix="incoming:")

    def open(self, expected=None, *, bootstrap=False, library=None):
        if expected and expected.startswith(self.incoming.prefix):
            return self.incoming.open(expected, library=library)
        if bootstrap and library and not expected:
            with self.regular.store.read() as tx:
                importing = self.regular._importing(tx, library)
            if importing:
                return self.incoming.open(bootstrap=True, library=library)
        return self.regular.open(expected, bootstrap=bootstrap)

    def close(self):
        self.regular.close()
        self.incoming.close()
