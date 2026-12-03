"""Read a digiKam SQLite catalog and preserve a path-only first-run baseline."""
import ctypes
import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import text

from pvi_core.assets.raster import EXTENSIONS
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link, path_key


def drive_serial(root):
    serial = ctypes.c_uint32()
    available = ctypes.windll.kernel32.GetVolumeInformationW(
        str(root.anchor), None, 0, ctypes.byref(serial), None, None, None, 0,
    )
    return f"{serial.value:08x}" if available else None


def mapped_root(root, identifier, specific):
    volume = urlsplit(identifier)
    values = parse_qs(volume.query)
    if os.name == "nt" and volume.scheme == "volumeid" and values.get("uuid"):
        if drive_serial(root) != values["uuid"][0].replace("-", "").lower():
            return None
        prefix = Path(root.anchor)
    elif volume.scheme == "volumeid" and values.get("path"):
        prefix = Path(values["path"][0])
    else:
        return None
    if not prefix.is_absolute():
        return None
    return safe_join(prefix, specific.strip("/"), "")


def safe_join(root, album, name):
    relative = Path(album.strip("/"))
    if relative.anchor or ".." in relative.parts or (name and (Path(name).name != name or name in {".", ".."})):
        return None
    return root / relative / name


def disk_stamp(path):
    try:
        if has_link(path):
            return None
        info = path.stat()
        if stat.S_ISREG(info.st_mode):
            return info.st_size, info.st_mtime_ns
    except OSError:
        pass
    return None


def catalog_candidates(root, database, stopping):
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            roots = db.execute("SELECT id,identifier,specificPath FROM AlbumRoots").fetchall()
            for identity, identifier, specific in roots:
                base = mapped_root(root, identifier, specific)
                if base is None or not (base.is_relative_to(root) or root.is_relative_to(base)):
                    continue
                rows = db.execute("""SELECT a.relativePath,i.name,i.fileSize,i.modificationDate,i.uniqueHash
                    FROM Albums a JOIN Images i ON i.album=a.id
                    WHERE a.albumRoot=? AND i.status=1 AND i.category=1""", (identity,))
                for album, name, size, modified, digest in rows:
                    if stopping.is_set():
                        return
                    path = safe_join(base, album, name)
                    if path is None or not path.is_relative_to(root) or path.suffix.lower()[1:] not in EXTENSIONS:
                        continue
                    stamp = disk_stamp(path)
                    try:
                        same = stamp and stamp[0] == size and stamp[1] // 1_000_000 == round(
                            datetime.fromisoformat(modified).timestamp() * 1000
                        )
                    except (TypeError, ValueError, OSError, OverflowError):
                        continue
                    if same:
                        yield {"path": path_key(path), "name": name, "size": size, "mtime_ns": stamp[1],
                               "unique_hash": digest}
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        raise PVIError("DIGIKAM_CATALOG_UNAVAILABLE", "无法读取 digiKam 扫描清单。", 409) from exc


def initialize_baseline(store, assets, jobs, library, job, stopping):
    params = {"lib": library["library_id"]}
    with store.read() as tx:
        flag = tx.connection.execute(text(
            "SELECT initialized FROM digikam_collections WHERE library_id=:lib"
        ), params).scalar()
    if flag != 0:
        return
    settings = assets.files.digikam_settings
    source = settings.adapter()
    if source is None:
        raise PVIError("DIGIKAM_NOT_ENABLED", "请先在「合集」中启用 digiKam 缩略图。", 409)
    database = settings.catalog_database(source.database)
    root = assets.validate_root(library["root"])
    rows = list(catalog_candidates(root, database, stopping))
    if stopping.is_set():
        return
    with store.write() as tx:
        if jobs.guard(tx, job["job_id"], job["lease_token"])["cancel_requested"]:
            return
        enabled = tx.connection.execute(text("""UPDATE digikam_collections SET initialized=1
            WHERE initialized=0 AND library_id=:lib"""), params).rowcount
        if rows and enabled:
            tx.connection.execute(text("""INSERT OR IGNORE INTO digikam_catalog_files
                (library_id,path,name,size,mtime_ns,unique_hash)
                VALUES(:lib,:path,:name,:size,:mtime_ns,:unique_hash)"""), [dict(row, **params) for row in rows])


def baseline_stamps(tx, lib, *, paths=None):
    params = {"lib": lib}
    source = "digikam_catalog_files d"
    if paths is not None:
        # Drive the lookup from the already bounded notification batch.
        params["paths"] = json.dumps(sorted({path_key(path) for path in paths}))
        source = "json_each(:paths) p CROSS JOIN digikam_catalog_files d ON d.path=p.value"
    return {path: (size, mtime) for path, size, mtime in tx.connection.execute(text(f"""
        SELECT d.path,d.size,d.mtime_ns FROM {source} WHERE d.library_id=:lib
        AND NOT EXISTS (SELECT 1 FROM asset_files f WHERE f.library_id=d.library_id
            AND f.normalized_path=d.path)"""), params)}
