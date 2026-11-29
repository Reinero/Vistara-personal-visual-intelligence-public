"""Low-scratch page reclamation under the caller's offline maintenance lock."""

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import directory_guard, has_link

_SHRINK_PAGES = 128
_TRANSACTION_SPACE = 512 * 1024**2


def _checkpoint(db):
    if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        raise PVIError("SOURCE_RECLAIM_WAL_BUSY", "数据库还有读取者，请退出程序后继续回收。", 409)


def _history_order(db):
    return (
        tuple(db.execute("SELECT operation_id FROM collection_lifecycle ORDER BY rowid")),
        tuple(db.execute("SELECT batch_id FROM people_imports ORDER BY rowid")),
    )


def enable_incremental_reclaim(store):
    """Install a verified replacement image, leaving the original in place until publication."""
    path = store.path.absolute()
    if has_link(path):
        raise PVIError("DATA_DIRECTORY_UNSAFE", "数据库路径不能包含链接或重解析点。", 409)
    store.engine.dispose()
    with directory_guard(path.parent), TemporaryDirectory(prefix="source-reclaim-", dir=path.parent) as directory:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None)) as db:
            mode = db.execute("PRAGMA auto_vacuum").fetchone()[0]
            if mode == 2:
                return False
            _checkpoint(db)
            if mode == 1:
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                _checkpoint(db)
                return False
            if shutil.disk_usage(path.parent).free < path.stat().st_size + _TRANSACTION_SPACE:
                raise PVIError("DISK_FULL", "首次来源回收需要容纳独立的新数据库和事务余量。", 409)
            staged = Path(directory) / path.name
            revision = db.execute("SELECT version_num FROM alembic_version").fetchone()
            history = _history_order(db)
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("VACUUM INTO ?", (str(staged),))
        with closing(sqlite3.connect(staged, isolation_level=None)) as target:
            if (
                target.execute("PRAGMA auto_vacuum").fetchone() != (2,)
                or target.execute("PRAGMA quick_check").fetchone() != ("ok",)
                or target.execute("PRAGMA foreign_key_check").fetchone() is not None
                or target.execute("SELECT version_num FROM alembic_version").fetchone() != revision
                or _history_order(target) != history
            ):
                raise PVIError("SOURCE_RECLAIM_INVALID_REPLACEMENT", "新数据库校验失败，原库可继续使用。", 409)
            if target.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise PVIError("SOURCE_RECLAIM_INVALID_REPLACEMENT", "新数据库未能启用 WAL，原库可继续使用。", 409)
        with staged.open("rb+") as handle:
            os.fsync(handle.fileno())
        shutil.copymode(path, staged)
        if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm")):
            raise PVIError("SOURCE_RECLAIM_WAL_BUSY", "数据库还有读取者，请退出程序后继续回收。", 409)
        if has_link(path):
            raise PVIError("DATA_DIRECTORY_UNSAFE", "数据库路径在回收期间发生变化。", 409)
        try:
            os.replace(staged, path)
        except OSError as exc:
            raise PVIError("SOURCE_RECLAIM_REPLACE_FAILED", "无法发布新数据库，原库可继续使用。", 409) from exc
    return True


def reclaim_reusable_pages(container):
    """Checkpoint small deletion transactions and return eligible tail pages to the volume."""
    store = container.store
    result = {"retired_projections": 0, "deleted": 0, "transactions": 0, "released_pages": 0}

    def checkpoint():
        with closing(sqlite3.connect(store.path, isolation_level=None)) as db:
            _checkpoint(db)

    checkpoint()
    while True:
        with store.write() as tx:
            step = container.source_sets.pub.retired_publications(tx, apply=True, batch=True)
        if not (step["retired_projections"] or step["deleted"]):
            break
        result["transactions"] += 1
        result["retired_projections"] += step["retired_projections"]
        result["deleted"] += step["deleted"]
        checkpoint()
    checkpoint()
    with closing(sqlite3.connect(store.path, isolation_level=None)) as db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        free = db.execute("PRAGMA freelist_count").fetchone()[0]
        if db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
            before = db.execute("PRAGMA page_count").fetchone()[0]
            while free:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    # The bundled SQLite can return after a single page per pragma invocation.
                    for _ in range(min(free, _SHRINK_PAGES)):
                        db.execute("PRAGMA incremental_vacuum(1)").fetchall()
                _checkpoint(db)
                remaining = db.execute("PRAGMA freelist_count").fetchone()[0]
                if remaining >= free:
                    raise PVIError("SOURCE_RECLAIM_NO_PROGRESS", "回收数据库空闲页失败，可重新执行回收。", 409)
                free = remaining
            result["released_pages"] = before - db.execute("PRAGMA page_count").fetchone()[0]
        result["reusable_pages"] = free
        result["reusable_bytes"] = result["reusable_pages"] * page_size
        result["database_bytes"] = store.path.stat().st_size
    return result
