"""Discover path changes without reopening or changing unchanged originals."""

import os
import stat
from collections import deque
from itertools import chain, islice
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import directory_guard, has_link, path_key

BATCH_SIZE = 256
MAX_PLAN_ITEMS = 16_384
RETRYABLE_READ_ERRORS = {"ASSET_FILE_MISSING", "CHANGED_DURING_READ"}


def latest_job(tx, library):
    return tx.connection.execute(
        text("SELECT max(rowid) FROM jobs WHERE library_id=:lib"), {"lib": library}
    ).scalar()


def readable_again(path):
    try:
        if has_link(path):
            return False
        with path.open("rb"):
            return True
    except OSError:
        return False


class ChangeBatches:
    """A bounded worklist retained across jobs from one notification scope."""

    def __init__(self):
        self.chunks = deque()
        self.predecessor = None
        self.revision = None
        self.truncated = False

    def prepare(self, changed, missing, truncated, revision):
        entries = iter(changed.items())
        absent = iter(missing)
        while True:
            upserts = dict(islice(entries, BATCH_SIZE))
            batch = list(islice(absent, BATCH_SIZE))
            if not upserts and not batch:
                break
            self.chunks.append({"upsert": upserts, "missing": batch})
        self.revision = revision
        self.truncated = truncated
        self.predecessor = None


def queue_changes(c, library, changes, before, epoch, plan):
    library_id = library["library_id"]
    with c.store.write() as tx:
        if c.jobs.background_paused(tx):
            return
        current = c.assets.library(tx, library_id)
        if ((epoch is None or c.store.epoch(tx) == epoch)
                and current["enabled"] and current["root"] == library["root"]
                and current["revision"] == library["revision"]
                and not c.jobs.busy(tx, library_id) and latest_job(tx, library_id) == before):
            c.workflows.queue(tx, library_id, catalog_only=True, changes=changes)
            if plan is not None:
                plan.predecessor = latest_job(tx, library_id)
                plan.chunks.popleft()
            return
    if plan is not None:
        plan.chunks.clear()
        plan.predecessor = None


def pending_changes(c, library, stopping, *, paths=None, epoch=None, plan=None):
    """Return true when the requested scope has been checked and needs no job."""
    from pvi_core.workflows.ingest import IMAGE_EXTENSIONS

    library_id, root = library["library_id"], Path(library["root"])
    with c.store.read() as tx:
        if c.jobs.busy(tx, library_id):
            return
        library = c.assets.library(tx, library_id)
        if not library["enabled"] or Path(library["root"]) != root:
            return False
        before = latest_job(tx, library_id)
        if plan is not None:
            outcome = tx.connection.execute(text("SELECT state FROM jobs WHERE rowid=:id"),
                                            {"id": before}).scalar()
            resume = (plan.predecessor is not None and plan.predecessor == before
                      and plan.revision == library["revision"] and outcome == "SUCCEEDED")
            if resume and not plan.chunks and not plan.truncated:
                return True
            if not resume:
                plan.chunks.clear()
                plan.predecessor = None
        use_plan = plan is not None and bool(plan.chunks)
        if not use_plan:
            if paths is None:
                tracked = tracked_files(tx, library_id, stopping=stopping)
            else:
                root = c.assets.validate_root(str(root))
                entries = {Path(path_key(collection_path(root, name))) for name in paths}
                scopes = [path for path in sorted(entries) if not any(parent in entries for parent in path.parents)]
                tracked = {}
                for path in scopes:
                    tracked.update(tracked_files(tx, library_id, path, stopping=stopping))

    if stopping.is_set():
        return False
    if use_plan:
        if not stopping.is_set():
            c.assets.validate_root(str(root))
            queue_changes(c, library, plan.chunks[0], before, epoch, plan)
        return False

    if paths is None:
        found = c.assets.walk(root, with_stat=True, stopping=stopping)
    else:
        found = chain.from_iterable(walk_changed_entry(c, path, stopping) for path in scopes)
    changed = {}
    limit = MAX_PLAN_ITEMS if plan is not None else BATCH_SIZE
    truncated = False
    for path, info in found:
        if stopping.is_set():
            return
        if path.suffix.lower() not in IMAGE_EXTENSIONS or not stat.S_ISREG(info.st_mode):
            continue
        old_stamp, retryable = tracked.pop(path_key(path), (None, False))
        stamp = (info.st_size, info.st_mtime_ns)
        if old_stamp != stamp or (retryable and readable_again(path)):
            if len(changed) < limit:
                changed[path.relative_to(root).as_posix()] = stamp
            else:
                truncated = True

    remaining = (Path(path) for path in tracked)
    missing = list(islice(
        (path.relative_to(root).as_posix() for path in remaining if path.is_relative_to(root)), limit + 1
    ))
    truncated |= len(missing) > limit
    missing = missing[:limit]
    if stopping.is_set():
        return False
    if not changed and not missing:
        return True
    if plan is not None:
        plan.prepare(changed, missing, truncated, library["revision"])
        changes = plan.chunks[0]
    else:
        changes = {"upsert": changed, "missing": missing}
    queue_changes(c, library, changes, before, epoch, plan)
    return False


def tracked_files(tx, library_id, entry=None, *, stopping=None):
    select = """SELECT normalized_path,size,mtime_ns,status,error_code FROM asset_files
                WHERE library_id=:lib AND status!='MISSING'"""
    values = {"lib": library_id}
    if entry is not None:
        key = path_key(entry)
        select = (select + " AND normalized_path=:entry UNION ALL " + select
                  + " AND normalized_path>=:start AND normalized_path<:end")
        values.update(entry=key, start=key + os.sep, end=key + chr(ord(os.sep) + 1))
    result = {}
    for path, size, mtime, status, error in tx.connection.execute(text(select), values):
        if stopping is not None and stopping.is_set():
            return result
        result[path] = ((size, mtime), status == "UNREADABLE" and error in RETRYABLE_READ_ERRORS)
    external = """SELECT d.path,d.size,d.mtime_ns FROM digikam_catalog_files d
        WHERE d.library_id=:lib AND NOT EXISTS (SELECT 1 FROM asset_files f
        WHERE f.library_id=d.library_id AND f.normalized_path=d.path)"""
    if entry is not None:
        external = (external + " AND d.path=:entry UNION ALL " + external
                    + " AND d.path>=:start AND d.path<:end")
    for path, size, mtime in tx.connection.execute(text(external), values):
        if stopping is not None and stopping.is_set():
            break
        result[path] = ((size, mtime), False)
    return result


def walk_changed_entry(c, path, stopping=None):
    if has_link(path):
        return
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        yield from c.assets.walk(path, with_stat=True, stopping=stopping)
    else:
        yield path, info


def collection_path(root, relative):
    name = Path(relative)
    if not name.parts or name.anchor or ".." in name.parts:
        raise PVIError("INVALID_SCAN_PATH", "合集同步路径异常。", 409)
    return root / name


def file_stamp(path):
    try:
        info = path.lstat()
    except OSError:
        return None, None
    return info.st_size, info.st_mtime_ns


def mark_missing(assets, store, tx, library, root, relative_names):
    if not relative_names:
        return 0
    count = 0
    root = assets.validate_root(str(root))
    with directory_guard(root):
        for name in relative_names:
            path = collection_path(root, name)
            try:
                unavailable = has_link(path)
                if not unavailable:
                    path.lstat()
            except FileNotFoundError:
                unavailable = True
            except OSError:
                continue
            if unavailable:
                result = tx.connection.execute(text("""
                    UPDATE asset_files SET status='MISSING',error_code=NULL,revision=revision+1
                    WHERE library_id=:lib AND normalized_path=:path AND status!='MISSING'
                """), {"lib": library, "path": path_key(path)})
                count += result.rowcount
                tx.connection.execute(text(
                    "DELETE FROM digikam_catalog_files WHERE library_id=:lib AND path=:path"
                ), {"lib": library, "path": path_key(path)})
    if count:
        store.bump(tx, "catalog", file_library=library)
    return count
