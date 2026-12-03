"""Import an explicitly selected digiKam collection without starting model work."""

import ctypes
import json
import os
import sqlite3
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from threading import Event
from unicodedata import normalize

from sqlalchemy import text

from pvi_core.assets.adapters.digikam_catalog import disk_stamp, mapped_root, safe_join
from pvi_core.assets.adapters.digikam_settings import detect_digikam
from pvi_core.assets.raster import EXTENSIONS
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link, path_key

KIND = "workflows.digikam_import"


@contextmanager
def reader(path):
    try:
        with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            yield db
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise PVIError("DIGIKAM_CATALOG_UNAVAILABLE", "无法读取 digiKam 核心数据库。", 409) from exc


def roots(db):
    drives = [Path("/")]
    if os.name == "nt":
        system = ctypes.windll.kernel32
        mask = system.GetLogicalDrives()
        drives = [Path(f"{chr(65 + i)}:/") for i in range(26)
                  if mask & (1 << i) and system.GetDriveTypeW(f"{chr(65 + i)}:\\") in {2, 3}]
    for identity, label, identifier, specific in db.execute(
        "SELECT id,label,identifier,specificPath FROM AlbumRoots ORDER BY id"
    ):
        paths = {candidate for drive in drives if (candidate := mapped_root(drive, identifier, specific))}
        yield identity, label, next(iter(paths)) if len(paths) == 1 else None


def preview(c, tx):
    path, _ = detect_digikam(catalog=True)
    require(path and path.is_file() and not has_link(path), "DIGIKAM_CATALOG_UNAVAILABLE",
            "未检测到本机 digiKam 核心数据库。", status=409)
    libraries = c.assets.repository.libraries(tx)
    choices = []
    with reader(path) as db:
        for identity, label, root in roots(db):
            online = bool(root and root.is_dir() and not has_link(root))
            if not online:
                choices.append({"root_id": identity, "label": label, "root": str(root) if root else None,
                                "mode": "offline", "library_id": None})
                continue
            overlaps = [r for r in libraries if root.is_relative_to(Path(r["root"]))
                        or Path(r["root"]).is_relative_to(root)]
            eligible = [r for r in overlaps if r["enabled"] and Path(r["root"]).is_relative_to(root)]
            for row in eligible or [None]:
                choices.append({"root_id": identity, "label": label, "root": row["root"] if row else str(root),
                                "library_id": row["library_id"] if row else None,
                                "mode": "update" if row else "conflict" if overlaps else "add"})
    signature = checksum([str(path), choices, [[r["library_id"], r["revision"]] for r in libraries]])
    mapped = {row["library_id"] for row in choices}
    return {"database": str(path), "choices": choices, "preview": signature,
            "unmapped": [r["display_name"] for r in libraries if r["library_id"] not in mapped]}


def queue(c, tx, current, root_id, target):
    choice = next((r for r in current["choices"] if r["root_id"] == root_id and r["library_id"] == target
                   and r["mode"] in {"add", "update"}), None)
    require(choice, "DIGIKAM_MAPPING_INVALID", "请选择在线且无冲突的合集映射。", status=409)
    return c.jobs.submit_digikam_import(tx, {**choice, "database": current["database"]})


def _labels(db):
    tags = {i: (pid, normalize("NFC", name or "")) for i, pid, name in db.execute("SELECT id,pid,name FROM Tags")}
    hidden = {i for i, prop in db.execute("SELECT tagid,property FROM TagProperties")
              if prop in {"person", "unknownPerson", "unconfirmedPerson", "ignoredPerson",
                          "faceEngineId", "faceEngineUuid", "internalTag", "isInternalTag"}}
    labels = {}
    for identity in tags:
        parts, seen, cursor = [], set(), identity
        while cursor in tags and cursor not in seen and cursor not in hidden:
            parent, label = tags[cursor]
            if not label or label.startswith(("_Digikam_", "_digikam_")):
                break
            seen.add(cursor)
            parts.append(label)
            cursor = parent
        if cursor in {0, -1, None} and parts:
            labels[identity] = "/".join(reversed(parts))
    return labels


def run(c, job, stopping: Event):
    p = job["payload"]
    jid, token = job["job_id"], job["lease_token"]
    with c.store.write() as tx:
        c.jobs.checkpoint(tx, jid, token, {"stage": "DIGIKAM_LOOKUP"})
    root = c.assets.validate_root(p["root"])
    with c.store.read() as tx:
        revision = c.store.revision(tx)
        known = {r.path: r for r in tx.connection.execute(text("""
            SELECT f.normalized_path AS path,f.file_id,f.asset_id,f.size,f.mtime_ns
            FROM asset_files f JOIN assets a USING(asset_id)
            WHERE f.library_id=:lib AND f.status='AVAILABLE' AND a.retired_at IS NULL
        """), {"lib": p["library_id"]})}
        occupied = dict(tx.connection.execute(text(
            "SELECT normalized_path,status FROM asset_files WHERE library_id=:lib"
        ), {"lib": p["library_id"]}).all())
        names = defaultdict(dict)
        for row in tx.connection.execute(text("""
            SELECT f.normalized_path,f.size,a.asset_id,a.sha256
            FROM asset_files f JOIN assets a USING(asset_id)
            WHERE a.retired_at IS NULL AND f.size IS NOT NULL AND f.status IN ('AVAILABLE','MISSING')
        """)):
            names[(Path(row.normalized_path).name.casefold(), row.size)][row.sha256] = row.asset_id
        identities = defaultdict(dict)
        for row in tx.connection.execute(text("""
            SELECT m.image_id,a.asset_id,a.sha256 FROM digikam_import_assets m
            JOIN digikam_import_sources s USING(library_id)
            JOIN assets a ON a.asset_id=m.asset_id
            WHERE s.database_path=:database AND a.retired_at IS NULL
        """), {"database": p["database"]}):
            identities[row.image_id][row.sha256] = row.asset_id
    matched, aliases, pending, tags, ratings, comments = {}, {}, {}, {}, {}, {}
    changed = unavailable = 0
    recorded_unreadable = other_recorded = 0
    hashed = hashed_bytes = 0
    verify = {}
    with reader(p["database"]) as db:
        origin = next((path for identity, _, path in roots(db) if identity == p["root_id"]), None)
        require(origin and root.is_relative_to(origin), "DIGIKAM_MAPPING_INVALID",
                "digiKam 根目录映射已变化。", status=409)
        labels = _labels(db)
        inspected = 0
        last_report = 0.0
        for iid, album, name, size, modified, digest in db.execute("""
            SELECT i.id,a.relativePath,i.name,i.fileSize,i.modificationDate,i.uniqueHash
            FROM Images i JOIN Albums a ON a.id=i.album
            WHERE a.albumRoot=? AND i.status=1 AND i.category=1 ORDER BY i.id
        """, (p["root_id"],)):
            if stopping.is_set():
                break
            inspected += 1
            now = time.monotonic()
            if now - last_report >= 1:
                with c.store.write() as tx:
                    c.jobs.checkpoint(tx, jid, token, {"stage": "DIGIKAM_MATCH", "processed": inspected - 1,
                                                       "reused": len(matched), "new": len(pending)})
                last_report = now
            path = safe_join(origin, album, name)
            if path is None or not path.is_relative_to(root) or path.suffix.lower()[1:] not in EXTENSIONS:
                continue
            stamp = disk_stamp(path)
            if stamp is None:
                unavailable += 1
                continue
            try:
                valid = stamp[0] == size and stamp[1] // 1_000_000 == round(
                    datetime.fromisoformat(modified).timestamp() * 1000
                )
            except (ValueError, TypeError, OverflowError, OSError):
                valid = False
            key = path_key(path)
            previous = known.get(key)
            if not valid or (previous and (previous.size, previous.mtime_ns) != stamp):
                changed += 1
                if previous and (previous.size, previous.mtime_ns) != stamp:
                    verify[path.relative_to(root).as_posix()] = list(stamp)
            elif previous:
                matched[iid] = (previous.file_id, previous.asset_id)
            elif key in occupied:
                if occupied[key] == "UNREADABLE":
                    recorded_unreadable += 1
                else:
                    other_recorded += 1
            else:
                candidates = identities[iid] | names.get((name.casefold(), size), {})
                if candidates:
                    def guard():
                        require(not stopping.is_set(), "TASK_CANCELLED", status=409)

                    try:
                        verified, sha = c.assets.files.stream_source(
                            path, root, c.assets.files.source_limit("ingest"), guard=guard,
                        )
                    except PVIError as exc:
                        if stopping.is_set():
                            break
                        if exc.code not in {"ASSET_FILE_MISSING", "CHANGED_DURING_READ", "PATH_OUTSIDE_LIBRARY",
                                            "FILE_TOO_LARGE", "UNSUPPORTED_FILE"}:
                            raise
                    else:
                        hashed += 1
                        hashed_bytes += verified.st_size
                        if (verified.st_size, verified.st_mtime_ns) == stamp and sha in candidates:
                            aliases[iid] = (path, stamp, candidates[sha])
                            continue
                pending[key] = (name, size, stamp[1], digest)
        with c.store.write() as tx:
            c.jobs.checkpoint(tx, jid, token, {"stage": "DIGIKAM_METADATA", "processed": inspected})
        for iid, tag in db.execute("""SELECT it.imageid,it.tagid FROM ImageTags it
            JOIN Images i ON i.id=it.imageid JOIN Albums a ON a.id=i.album
            WHERE a.albumRoot=? AND i.status=1 AND i.category=1""", (p["root_id"],)):
            if (iid in matched or iid in aliases) and tag in labels:
                key = checksum([p["database"], tag])
                tags[iid, key] = labels[tag]
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='ImageInformation'").fetchone():
            for iid, rating in db.execute("""SELECT n.imageid,n.rating FROM ImageInformation n
                JOIN Images i ON i.id=n.imageid JOIN Albums a ON a.id=i.album
                WHERE a.albumRoot=? AND i.status=1 AND i.category=1
                  AND typeof(n.rating)='integer' AND n.rating BETWEEN 1 AND 5""", (p["root_id"],)):
                if iid in matched or iid in aliases:
                    ratings[iid] = (rating,)
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='ImageComments'").fetchone():
            for iid, cid, kind, language, author, date, body in db.execute("""
                SELECT n.imageid,n.id,n.type,n.language,n.author,n.date,n.comment
                FROM ImageComments n JOIN Images i ON i.id=n.imageid JOIN Albums a ON a.id=i.album
                WHERE a.albumRoot=? AND i.status=1 AND i.category=1
                  AND n.type IN (1,2,3) AND typeof(n.comment)='text' AND length(trim(n.comment))>0
            """, (p["root_id"],)):
                if iid in matched or iid in aliases:
                    comments[iid, cid] = (kind, language, author, date, body)
    aliases = {iid: entry for iid, entry in aliases.items() if disk_stamp(entry[0]) == entry[1]}
    with c.store.write() as tx:
        held = c.jobs.guard(tx, jid, token)
        if stopping.is_set() or held["cancel_requested"]:
            c.jobs.yield_claim(tx, jid, token, expected_kind=KIND)
            return
        require(c.store.revision(tx) == revision, "DIGIKAM_IMPORT_STALE",
                "图库已变化，请从合集重新预览。", status=409)
        if p["library_id"]:
            library = c.assets.library(tx, p["library_id"])
            require(library["enabled"] and not library["retired_at"] and path_key(root) == library["root_key"],
                    "DIGIKAM_IMPORT_STALE", status=409)
        else:
            library = c.assets.register(tx, str(root), p["label"] or root.name)
        lib = library["library_id"]
        for iid, (path, stamp, aid) in aliases.items():
            fid = c.assets.repository.attach_verified_original(tx, lib, path, aid, stamp)
            matched[iid] = (fid, aid)
        tags = {key: label for key, label in tags.items() if key[0] in matched}
        ratings = {iid: rating for iid, rating in ratings.items() if iid in matched}
        comments = {key: row for key, row in comments.items() if key[0] in matched}
        if _publish(tx, lib, p, matched, pending, tags, ratings, comments):
            c.store.bump(tx)
        counts = {"processed": inspected, "total": inspected, "library_id": lib, "reused": len(matched), "new": len(pending),
                  "recorded_unreadable": recorded_unreadable, "other_recorded": other_recorded,
                  "changed": changed, "missing": unavailable, "imported_tags": len(tags),
                  "verified_aliases": len(aliases), "hashed": hashed, "hashed_bytes": hashed_bytes,
                  "imported_ratings": len(ratings), "imported_comments": len(comments)}
        if verify and not p.get("refresh_only") and not c.jobs.busy(tx, lib):
            followup = c.workflows.queue(tx, lib, catalog_only=True, changes={"upsert": verify, "missing": []},
                                         digikam_materialize=True)
            counts["verify_job_id"] = followup["job_id"]
        c.jobs.checkpoint(tx, jid, token, counts)
        c.jobs.finish(tx, jid, token, "SUCCEEDED")


def _publish(tx, lib, payload, matched, pending, tags, ratings, comments):
    db = tx.connection
    args = {"lib": lib}
    current = db.execute(text("""SELECT database_path,root_id,root_key FROM digikam_import_sources
        WHERE library_id=:lib"""), args).first()
    initialized = db.execute(text("SELECT initialized FROM digikam_collections WHERE library_id=:lib"), args).scalar()
    old_rows = db.execute(text("""SELECT path,name,size,mtime_ns,unique_hash
        FROM digikam_catalog_files WHERE library_id=:lib"""), args).all() if current is None else []
    before = json.dumps([initialized, [list(row) for row in old_rows]])
    altered = bool(db.execute(text("""INSERT INTO digikam_import_sources VALUES(:lib,:database,:root_id,:root,:before)
        ON CONFLICT(library_id) DO UPDATE SET database_path=excluded.database_path,
        root_id=excluded.root_id, root_key=excluded.root_key
        WHERE (database_path,root_id,root_key) IS NOT (excluded.database_path,excluded.root_id,excluded.root_key)
    """), {**payload, **args, "before": before}).rowcount)
    altered |= bool(db.execute(text("""INSERT INTO digikam_collections VALUES(:lib,1)
        ON CONFLICT(library_id) DO UPDATE SET initialized=1 WHERE initialized<>1"""), args).rowcount)
    groups = [
        ("digikam_catalog_files", "path", "name,size,mtime_ns,unique_hash", pending),
        ("digikam_import_assets", "image_id", "file_id,asset_id", matched),
        ("digikam_import_tags", "image_id,tag_key", "label", {key: (v,) for key, v in tags.items()}),
        ("digikam_import_ratings", "image_id", "rating", ratings),
        ("digikam_import_comments", "image_id,comment_id", "kind,language,author,comment_date,body", comments),
    ]
    for table, keys, fields, desired in groups:
        columns = keys.split(",")
        width = len(columns)
        old = {tuple(row[:width]): tuple(row[width:]) for row in db.execute(text(
            f"SELECT {keys},{fields} FROM {table} WHERE library_id=:lib"), args)}
        new = {(key if isinstance(key, tuple) else (key,)): value for key, value in desired.items()}
        changes = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
        altered |= bool(changes)
        params = [args | {f"k{i}": value for i, value in enumerate(key)} for key in changes if key in old]
        if params:
            conditions = " AND ".join(f"{name}=:k{i}" for i, name in enumerate(columns))
            db.execute(text(f"DELETE FROM {table} WHERE library_id=:lib AND {conditions}"), params)
        rows = [args | {f"v{i}": value for i, value in enumerate((*key, *new[key]))}
                for key in changes if key in new]
        if rows:
            binds = ",".join(f":v{i}" for i in range(width + len(fields.split(","))))
            db.execute(text(f"INSERT INTO {table}(library_id,{keys},{fields}) VALUES(:lib,{binds})"), rows)
    return altered


def refresh_bound(jobs, tx, lib):
    source = tx.connection.execute(text("""
        SELECT s.database_path AS "database",s.root_id,l.root,l.display_name AS label
        FROM digikam_import_sources s JOIN libraries l USING(library_id)
        WHERE s.library_id=:lib AND l.enabled=1 AND l.retired_at IS NULL
    """), {"lib": lib}).mappings().first()
    if source:
        jobs.submit_digikam_import(tx, {**source, "library_id": lib, "refresh_only": True})


def source_comments(tx, asset_id):
    return [dict(row) for row in tx.connection.execute(text("""
        SELECT DISTINCT r.kind,r.language,r.author,r.comment_date,r.body FROM digikam_import_assets m
        JOIN digikam_import_comments r USING(library_id,image_id)
        JOIN libraries l USING(library_id)
        JOIN asset_files f ON f.file_id=m.file_id AND f.asset_id=m.asset_id AND f.library_id=m.library_id
        WHERE m.asset_id=:asset AND l.enabled=1 AND l.retired_at IS NULL AND f.status='AVAILABLE'
        ORDER BY r.kind DESC,r.language,r.author,r.comment_date,r.body
    """), {"asset": asset_id}).mappings()]


def remove(c, tx, library_id):
    db = tx.connection
    args = {"lib": library_id}
    require(not c.jobs.busy(tx, library_id), "LIBRARY_BUSY", "请等待当前合集任务完成。", status=409)
    running = db.execute(text("""SELECT 1 FROM jobs WHERE kind=:kind AND state IN ('QUEUED','RUNNING')
        AND json_extract(payload_json,'$.library_id')=:lib"""), args | {"kind": KIND}).scalar()
    require(not running, "LIBRARY_BUSY", "请等待当前导入任务完成。", status=409)
    snapshot = db.execute(text("SELECT previous_catalog FROM digikam_import_sources WHERE library_id=:lib"), args).scalar()
    if snapshot is None:
        return
    initialized, rows = json.loads(snapshot)
    db.execute(text("DELETE FROM digikam_import_sources WHERE library_id=:lib"), args)
    db.execute(text("DELETE FROM digikam_collections WHERE library_id=:lib"), args)
    if initialized is not None:
        db.execute(text("INSERT INTO digikam_collections VALUES(:lib,:init)"), args | {"init": initialized})
        if rows:
            db.execute(text("""INSERT INTO digikam_catalog_files VALUES(:lib,:path,:name,:size,:mtime,:digest)"""),
                       [args | dict(zip(("path", "name", "size", "mtime", "digest"), row, strict=True)) for row in rows])
    c.store.bump(tx)
