"""Verify and adopt external thumbnails for previously imported assets."""

import json
import sqlite3
import stat
from pathlib import Path

from PIL import Image
from sqlalchemy import text

from pvi_core.assets.adapters.digikam_settings import local_database
from pvi_core.assets.adapters.digikam_thumbnails import DigiKamThumbnails
from pvi_core.assets.raster import DiskRaster
from pvi_core.jobs.public import DIGIKAM_THUMBNAIL_REUSE
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link

BATCH_SIZE = 64
SOURCE_ERRORS = {
    "PATH_OUTSIDE_LIBRARY", "ASSET_FILE_MISSING", "UNSUPPORTED_FILE", "FILE_TOO_LARGE",
    "ASSET_CONTENT_CHANGED", "CHANGED_DURING_READ",
}
ELIGIBLE = """a.retired_at IS NULL AND a.format IN ('JPEG','PNG','WEBP')
    AND a.thumbnail_ref LIKE 'thumb-v1-%'
    AND EXISTS (
      SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
      WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1 AND l.retired_at IS NULL
    )"""


def ensure(c, tx, *, retry=False):
    settings = c.assets.files.digikam_settings
    selection = settings.reuse_selection(tx)
    if selection is None:
        return
    latest = tx.connection.execute(text("""
        SELECT state FROM jobs WHERE kind=:kind
          AND json_extract(payload_json,'$.generation')=:generation
          AND json_extract(payload_json,'$.database')=:database
        ORDER BY rowid DESC LIMIT 1
    """), {"kind": DIGIKAM_THUMBNAIL_REUSE, **selection}).scalar()
    if latest is None or (retry and latest in {"FAILED", "CANCELLED"}):
        c.jobs.submit_digikam_thumbnail_reuse(tx, selection)


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _match(files, reader, db, row, entry, *, stopping):
    path, root = Path(entry["normalized_path"]), Path(entry["root"])
    if has_link(path) or not path.resolve().is_relative_to(root.resolve()):
        return None
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > files.source_limit("ingest"):
        return None
    if entry["size"] != info.st_size or (entry["mtime_ns"] is not None and entry["mtime_ns"] != info.st_mtime_ns):
        return None
    with Image.open(path) as image:
        orientation = image.getexif().get(274, 1)
        if type(orientation) is not int or not 1 <= orientation <= 8:
            return None
        size = image.size[::-1] if orientation >= 5 else image.size
    ref = reader.reference(DiskRaster(path, info.st_size, row["sha256"]), info, row["sha256"],
                           orientation, size, files.limits.thumbnail_size, db=db)
    if ref is None:
        return None

    def guard():
        if stopping.is_set():
            raise PVIError("TASK_CANCELLED", "运行时停止，等待接续。", 409)

    verified, _ = files.stream_source(
        path, root, files.source_limit("ingest"), expected=row["sha256"], guard=guard,
    )
    if _stamp(info) == _stamp(verified) and reader.read(ref) is not None:
        return ref if _stamp(path.stat()) == _stamp(verified) else None
    return None


def run(c, job, stopping):
    files = c.assets.files
    settings = files.digikam_settings
    identity, token = job["job_id"], job["lease_token"]
    selection = {k: job["payload"][k] for k in ("database", "generation")}
    counts = dict(job["checkpoint"])
    with c.store.write() as tx:
        if settings.reuse_selection(tx) != selection or c.jobs.guard(tx, identity, token)["cancel_requested"]:
            c.jobs.finish(tx, identity, token, "CANCELLED")
            return
        if "limit_row" not in counts:
            limit_row = tx.connection.execute(text("SELECT COALESCE(MAX(rowid),0) FROM assets")).scalar_one()
            total = tx.connection.execute(text(f"SELECT count(*) FROM assets a WHERE {ELIGIBLE}")).scalar_one()
            counts.update(limit_row=limit_row, total=total, processed=0, matched=0, unmatched=0)
    database = local_database(selection["database"])
    if database is None or not settings.decoder.is_file():
        raise PVIError("DIGIKAM_DATABASE_INVALID", "digiKam 缩略图库或解码器暂不可用，请检查设置后重新保存。", 409)
    reader = DigiKamThumbnails(database, settings.decoder, slots=settings.slots)

    with c.store.read() as tx:
        rows = tx.connection.execute(text(f"""
            SELECT a.rowid AS cursor,a.asset_id,a.sha256,a.thumbnail_ref
            FROM assets a WHERE a.rowid>:after AND a.rowid<=:stop AND {ELIGIBLE}
            ORDER BY a.rowid LIMIT :limit
        """), {"after": counts.get("after", 0), "stop": counts["limit_row"], "limit": BATCH_SIZE}).mappings().all()
        candidates = {row["asset_id"]: [] for row in rows}
        for entry in tx.connection.execute(text("""
            SELECT f.file_id,f.asset_id,f.normalized_path,f.size,f.mtime_ns,f.revision,l.root
            FROM json_each(:ids) selected CROSS JOIN asset_files f ON f.asset_id=selected.value
            JOIN libraries l USING(library_id)
            WHERE f.status='AVAILABLE' AND l.enabled=1 AND l.retired_at IS NULL
            ORDER BY f.normalized_path
        """), {"ids": json.dumps(list(candidates))}).mappings():
            candidates[entry["asset_id"]].append(entry)
    completed = []
    with reader.connect() as db:
        for row in rows:
            if stopping.is_set():
                break
            match = None
            for entry in candidates[row["asset_id"]]:
                try:
                    ref = _match(files, reader, db, row, entry, stopping=stopping)
                except sqlite3.Error as exc:
                    raise PVIError("DIGIKAM_DATABASE_INVALID", "读取 digiKam 缩略图库失败。", 409) from exc
                except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                    continue
                except PVIError as exc:
                    if stopping.is_set():
                        break
                    if exc.code in SOURCE_ERRORS:
                        continue
                    raise
                if ref is not None:
                    match = (ref, entry)
                    break
            if stopping.is_set() and match is None:
                break
            completed.append((row, match))

    with c.store.write() as tx:
        running = c.jobs.guard(tx, identity, token)
        if running["cancel_requested"] or settings.reuse_selection(tx) != selection:
            c.jobs.finish(tx, identity, token, "CANCELLED")
            return
        for row, match in completed:
            switched = False
            if match:
                ref, entry = match
                switched = bool(tx.connection.execute(text("""
                    UPDATE assets SET thumbnail_ref=:ref
                    WHERE asset_id=:id AND sha256=:sha AND retired_at IS NULL AND thumbnail_ref=:old
                      AND EXISTS (
                        SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
                        WHERE f.file_id=:file AND f.asset_id=:id AND f.normalized_path=:path
                          AND f.revision=:revision AND f.size=:size AND f.mtime_ns IS :mtime
                          AND f.status='AVAILABLE' AND l.enabled=1 AND l.retired_at IS NULL AND l.root=:root
                      )
                """), {"ref": ref, "id": row["asset_id"], "sha": row["sha256"], "old": row["thumbnail_ref"],
                       "file": entry["file_id"], "path": entry["normalized_path"], "root": entry["root"],
                       "revision": entry["revision"], "size": entry["size"], "mtime": entry["mtime_ns"]}).rowcount)
            counts["matched" if switched else "unmatched"] += 1
            counts["processed"] += 1
            counts["after"] = row["cursor"]
        if not stopping.is_set() and len(rows) < BATCH_SIZE:
            counts["total"] = counts["processed"]
            c.jobs.checkpoint(tx, identity, token, counts)
            c.jobs.finish(tx, identity, token, "SUCCEEDED")
        else:
            c.jobs.checkpoint(tx, identity, token, counts)
            c.jobs.yield_claim(tx, identity, token, expected_kind=DIGIKAM_THUMBNAIL_REUSE)
