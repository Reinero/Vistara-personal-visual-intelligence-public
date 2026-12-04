"""Retire confirmed missing collection paths and reclaim their managed media."""

import json
import re
import stat
from collections import defaultdict
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.people_move_reservation import pending_move, require_unreserved_libraries
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.people.retirement import remove_observations
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.workflows.collection_storage import _THUMBNAIL

ACTION = "collections.cleanup_missing"
CLEANED = "COLLECTION_MISSING_CLEANED"
PENDING = "collection-missing-cache:"
_RENDITION_REF = re.compile(r"renditions-cache/[a-f0-9]{64}(?:\.json|-[a-f0-9]{64}\.bin)")


def _missing_rows(root, rows, stopping=None):
    # Cache directory checks within this pass. Permission and link failures
    # are unknown, while a missing child of a verified directory is absent.
    parents = {root: "directory"}

    def parent_state(path):
        unchecked = []
        while path not in parents:
            unchecked.append(path)
            path = path.parent
        state = parents[path]
        for directory in reversed(unchecked):
            if state == "directory":
                try:
                    info = directory.lstat()
                    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        state = "unknown"
                except FileNotFoundError:
                    state = "missing"
                except OSError:
                    state = "unknown"
            parents[directory] = state
        return state

    missing, unknown = [], 0
    for index, row in enumerate(rows):
        if stopping is not None and index % 64 == 0 and stopping.is_set():
            raise InterruptedError("cleanup paused")
        path = Path(row.normalized_path)
        if path == root or not path.is_relative_to(root) or ".." in path.parts:
            unknown += 1
            continue
        state = parent_state(path.parent)
        if state == "directory":
            try:
                info = path.lstat()
                state = (
                    "present" if stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400
                    else "unknown"
                )
            except FileNotFoundError:
                state = "missing"
            except OSError:
                state = "unknown"
        if state == "missing":
            try:
                state = "unknown" if has_link(path) else "missing"
            except OSError:
                state = "unknown"
        if state == "missing":
            missing.append(row)
        elif state == "unknown":
            unknown += 1
    return missing, unknown


def _pending(db, library_id, *, consolidate=True):
    rows = {}
    for encoded in db.execute(text("""
        SELECT value FROM app_state
        WHERE name=:name OR (:all AND name LIKE :pattern)
        ORDER BY name
    """), {"name": PENDING + library_id, "all": consolidate and library_id == "all", "pattern": PENDING + "%"}).scalars():
        rows.update(json.loads(encoded))
    return {
        ref: entry for ref, entry in rows.items()
        if _RENDITION_REF.fullmatch(ref)
        or (ref.startswith("thumbnails/") and _THUMBNAIL.fullmatch(ref[len("thumbnails/"):]))
    }


def _file_stamp(path):
    if has_link(path):
        return None
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]


def plan_missing(c, tx, library_id, *, job_id=None, confirmed_ids=None, unknown_count=0, stopping=None):
    db = tx.connection
    libraries = db.execute(text("""
        SELECT library_id, root, display_name, revision FROM libraries
        WHERE (:id='all' OR library_id=:id) AND retired_at IS NULL ORDER BY library_id
    """), {"id": library_id}).all()
    if not libraries and library_id != "all":
        raise PVIError("LIBRARY_NOT_FOUND", "找不到此合集。", 404)
    missing, unknown, roots = [], unknown_count, []
    for library in libraries:
        if confirmed_ids is None:
            rows = db.execute(text("""
                SELECT file_id, normalized_path, asset_id, revision FROM asset_files
                WHERE library_id=:id AND error_code IS NOT :cleaned ORDER BY file_id
            """), {"id": library.library_id, "cleaned": CLEANED}).all()
        else:
            rows = db.execute(text("""
                SELECT f.file_id, f.normalized_path, f.asset_id, f.revision
                FROM json_each(:ids) i JOIN asset_files f ON f.file_id=i.value
                WHERE f.library_id=:id AND f.error_code IS NOT :cleaned ORDER BY f.file_id
            """), {"id": library.library_id, "ids": confirmed_ids, "cleaned": CLEANED}).all()
        try:
            root = c.assets.validate_root(library.root)
            with directory_guard(root):
                info = root.stat()
                absent, uncertain = _missing_rows(root, rows, stopping)
                after = root.stat()
                if (info.st_dev, info.st_ino) != (after.st_dev, after.st_ino):
                    raise FileNotFoundError(root)
            missing.extend(absent)
            unknown += uncertain
            roots.append([list(library), info.st_dev, info.st_ino])
        except InterruptedError:
            raise
        except (OSError, PVIError) as exc:
            raise PVIError("COLLECTION_ROOT_UNAVAILABLE",
                           f"无法核实合集「{library.display_name}」的目录，请确认磁盘已连接并可访问。", 409) from exc

    ids = json.dumps([row.file_id for row in missing])
    asset_ids = {row.asset_id for row in missing if row.asset_id}
    exclusive = db.execute(text("""
        SELECT a.asset_id, a.sha256, a.thumbnail_ref FROM assets a
        WHERE a.retired_at IS NULL AND a.asset_id IN (SELECT value FROM json_each(:assets))
          AND NOT EXISTS (
              SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
              WHERE f.asset_id=a.asset_id AND l.retired_at IS NULL AND f.error_code IS NOT :cleaned
                AND f.file_id NOT IN (SELECT value FROM json_each(:files))
          )
        ORDER BY a.asset_id
    """), {"assets": json.dumps(sorted(asset_ids)), "files": ids, "cleaned": CLEANED}).all()

    paths = {}
    for _, digest, ref in exclusive:
        if ref and _THUMBNAIL.fullmatch(ref) and Path(ref).stem == digest:
            paths["thumbnails/" + ref] = digest
    for digest, manifest, media, *_ in c.assets.files.renditions.cache_pairs({r.sha256 for r in exclusive}):
        paths["renditions-cache/" + manifest] = digest
        paths["renditions-cache/" + media] = digest
    root_data = Path(c.settings.data_dir)
    planned = _pending(db, library_id)
    for ref, digest in paths.items():
        try:
            if signature := _file_stamp(root_data / ref):
                planned[ref] = [digest, signature]
        except OSError:
            continue
    busy = db.execute(text("""
        SELECT EXISTS(SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING') AND job_id IS NOT :own)
    """), {"own": job_id}).scalar_one()
    view = {
        "library": "所有合集" if library_id == "all" else libraries[0].display_name,
        "collection_count": len(libraries), "missing_files": len(missing),
        "retired_assets": len(exclusive), "shared_assets": len(asset_ids) - len(exclusive),
        "unknown_files": unknown, "cache_files": len(planned),
        "cache_bytes": sum(signature[-1] for _, signature in planned.values()), "blocked": bool(busy),
    }
    stamp = checksum([c.store.epoch(tx), library_id, roots,
                      view, [list(r) for r in missing], [list(r) for r in exclusive], planned])
    return view, stamp, ids, exclusive, planned


def apply_missing(c, tx, library_id, expected, *, job_id=None, confirmed_ids=None, unknown_count=0):
    if library_id == "all":
        require(not pending_move(tx), "PEOPLE_MOVE_BUSY", "请等待人物文件移动或恢复完成后再清理。")
    else:
        require_unreserved_libraries(tx, (library_id,))
    view, stamp, files, assets, planned = plan_missing(
        c, tx, library_id, job_id=job_id, confirmed_ids=confirmed_ids, unknown_count=unknown_count
    )
    if stamp != expected:
        raise PVIError("COLLECTION_PREVIEW_STALE", "文件或清理范围已变化，请重新预览。", 409)
    if view["blocked"]:
        raise PVIError("COLLECTION_SCAN_BUSY", "后台任务仍在排队或运行，请等任务结束。", 409)
    db = tx.connection
    if view["missing_files"]:
        db.execute(text("""
            DELETE FROM asset_files WHERE file_id IN (SELECT value FROM json_each(:ids))
            AND file_id NOT IN (SELECT file_id FROM ingest_items WHERE file_id IS NOT NULL)
        """), {"ids": files})
        db.execute(text("""
            UPDATE asset_files SET status='MISSING',error_code=:code,status_before_disable='MISSING',revision=revision+1
            WHERE file_id IN (SELECT value FROM json_each(:ids))
        """), {"ids": files, "code": CLEANED})
        c.store.bump(tx)
    projection = None
    if assets:
        asset_ids = {row.asset_id for row in assets}
        params = {"ids": json.dumps(sorted(asset_ids))}
        remove_observations(tx, asset_ids)
        db.execute(text("""
            DELETE FROM tag_prediction_assignments WHERE asset_id IN (SELECT value FROM json_each(:ids))
        """), params)
        db.execute(text("""
            UPDATE assets SET retired_at=:stamp,thumbnail_ref=NULL,phash=NULL
            WHERE asset_id IN (SELECT value FROM json_each(:ids))
        """), params | {"stamp": now()})
        c.store.bump(tx, "prediction")
        if c.tag_governance.active(tx)["projection_id"]:
            projection = c.tag_projection.rebuild(tx)["job_id"]
    if planned:
        if library_id == "all":
            db.execute(text("DELETE FROM app_state WHERE name LIKE :pattern"), {"pattern": PENDING + "%"})
        db.execute(text("""
            INSERT INTO app_state(name,value) VALUES(:name,:value)
            ON CONFLICT(name) DO UPDATE SET value=excluded.value
        """), {"name": PENDING + library_id, "value": json.dumps(planned)})
    return dict(view, operation_id=uid(), projection_job=projection, cache_refs=sorted(planned))


def finish_missing(c, library_id, receipt, *, claim=None):
    """Reclaim committed candidates and persist one user-visible outcome per receipt."""
    with c.store.write() as tx:
        if claim is not None:
            c.jobs.guard(tx, *claim)
        db = tx.connection
        operation = receipt["operation_id"]
        selected = set(receipt.pop("cache_refs"))
        history = c.store.audit_history(tx, operation, [ACTION])
        if history:
            return receipt | history[0]["data"]["result"]
        # A bulk receipt owns the consolidated queue; do not absorb a later single-collection cleanup.
        planned = _pending(db, library_id) if library_id != "all" else _pending(db, library_id, consolidate=False)
        active = set(db.execute(text("""
            SELECT sha256 FROM assets WHERE retired_at IS NULL AND sha256 IN (SELECT value FROM json_each(:ids))
        """), {"ids": json.dumps(sorted({digest for digest, _ in planned.values()}))}).scalars())
        by_folder = defaultdict(list)
        remaining = dict(planned)
        cache_root = Path(c.settings.data_dir)
        for ref in selected & planned.keys():
            digest, _ = planned[ref]
            if digest in active:
                remaining.pop(ref)
            else:
                by_folder[(cache_root / ref).parent].append(ref)
        released = removed = 0
        busy = db.execute(text("""
            SELECT EXISTS(SELECT 1 FROM jobs WHERE state='RUNNING' AND kind IN
                ('workflows.library_ingest','workflows.scoped_ingest','assets.rendition_prepare'))
        """)).scalar_one()
        if not busy:
            for folder, refs in by_folder.items():
                try:
                    with directory_guard(folder):
                        for ref in refs:
                            path = cache_root / ref
                            expected = planned[ref][1]
                            try:
                                if _file_stamp(path) == expected:
                                    path.unlink()
                                    removed += 1
                                    released += expected[-1]
                                remaining.pop(ref)
                            except FileNotFoundError:
                                remaining.pop(ref)
                            except OSError:
                                continue
                except (PVIError, OSError):
                    # A missing cache directory leaves nothing to reclaim.
                    for ref in refs:
                        try:
                            (cache_root / ref).lstat()
                        except FileNotFoundError:
                            remaining.pop(ref, None)
                        except OSError:
                            pass
        params = {"name": PENDING + library_id}
        if remaining:
            db.execute(text("UPDATE app_state SET value=:value WHERE name=:name"),
                       params | {"value": json.dumps(remaining)})
        else:
            db.execute(text("DELETE FROM app_state WHERE name=:name"), params)
        pending_count = len(selected & remaining.keys())
        result = {"removed_cache_files": removed, "released_bytes": released, "pending_cache_files": pending_count}
        c.store.audit(tx, ACTION, operation, {
            "state": "PARTIAL" if pending_count else "SUCCEEDED", "collection": receipt["library"],
            "missing_files": receipt["missing_files"], "retired_assets": receipt["retired_assets"], "result": result,
        })
        return receipt | result


def run_missing(c, job, stopping):
    jid, token = job["job_id"], job["lease_token"]
    library, expected = job["payload"]["library"], job["payload"]["fingerprint"]
    receipt = job["checkpoint"].get("receipt")
    if receipt is None:
        try:
            with c.store.read() as tx:
                view, stamp, ids, _, _ = plan_missing(c, tx, library, job_id=jid, stopping=stopping)
        except InterruptedError:
            return
        if stamp != expected:
            raise PVIError("COLLECTION_PREVIEW_STALE", "文件或清理范围已变化，请重新预览。", 409)
        with c.store.write() as tx:
            current = c.jobs.guard(tx, jid, token)
            if current["cancel_requested"]:
                c.jobs.finish(tx, jid, token, "CANCELLED")
                return
            if stopping.is_set():
                return
            receipt = apply_missing(c, tx, library, expected, job_id=jid,
                                    confirmed_ids=ids, unknown_count=view["unknown_files"])
            c.jobs.checkpoint(tx, jid, token, {"receipt": receipt})
    result = finish_missing(c, library, dict(receipt), claim=(jid, token))
    with c.store.write() as tx:
        c.jobs.checkpoint(tx, jid, token, {k: result[k] for k in
                          ("missing_files", "released_bytes", "pending_cache_files")})
        c.jobs.finish(tx, jid, token, "SUCCEEDED")
