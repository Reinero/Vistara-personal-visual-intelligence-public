"""Discover path changes without reopening or changing unchanged originals."""

import stat
from itertools import islice
from pathlib import Path

from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import directory_guard, has_link

BATCH_SIZE = 256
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


def pending_changes(c, library, stopping):
    from pvi_core.workflows.ingest import IMAGE_EXTENSIONS

    library_id, root = library["library_id"], Path(library["root"])
    with c.store.read() as tx:
        if c.jobs.busy(tx, library_id):
            return
        before = latest_job(tx, library_id)
        tracked = {
            path: ((size, mtime), status == "UNREADABLE" and error in RETRYABLE_READ_ERRORS)
            for path, size, mtime, status, error in tx.connection.execute(text("""
                SELECT normalized_path,size,mtime_ns,status,error_code FROM asset_files
                WHERE library_id=:lib AND status!='MISSING'
            """), {"lib": library_id})
        }

    changed = {}
    for path, info in c.assets.walk(root, with_stat=True):
        if stopping.is_set():
            return
        if path.suffix.lower() not in IMAGE_EXTENSIONS or not stat.S_ISREG(info.st_mode):
            continue
        old_stamp, retryable = tracked.pop(path_key(path), (None, False))
        stamp = (info.st_size, info.st_mtime_ns)
        if len(changed) < BATCH_SIZE and (old_stamp != stamp or (retryable and readable_again(path))):
            changed[path.relative_to(root).as_posix()] = stamp

    paths = (Path(path) for path in tracked)
    missing = list(islice(
        (path.relative_to(root).as_posix() for path in paths if path.is_relative_to(root)), BATCH_SIZE
    ))
    if (not changed and not missing) or stopping.is_set():
        return
    with c.store.write() as tx:
        current = c.assets.library(tx, library_id)
        if (current["enabled"] and current["root"] == library["root"] and not c.jobs.busy(tx, library_id)
                and latest_job(tx, library_id) == before):
            c.workflows.queue(tx, library_id, catalog_only=True, changes={"upsert": changed, "missing": missing})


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
    if count:
        store.bump(tx, "catalog")
    return count
