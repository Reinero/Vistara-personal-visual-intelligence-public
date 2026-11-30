"""Clear selected scan results while preserving shared assets and frozen provenance."""

import hashlib
import json
import os
from collections import defaultdict
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError, uid
from pvi_core.people.retirement import remove_observations
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.vision.prediction_storage import MAX_RECORD_BYTES, encode_output, read_frame
from pvi_core.workflows.collection_storage import _PREDICTION, _size
from pvi_core.workflows.tagging import COLLECTION_RESET_PREFIX


def _busy(connection, kind):
    predicate = (
        "kind LIKE 'workflows.tags.%' OR kind IN ('workflows.library_ingest','workflows.scoped_ingest')"
        if kind == "tags" else "kind LIKE 'people.%'"
    )
    return connection.execute(text(f"""
        SELECT j.job_id, j.state FROM jobs j
        WHERE ({predicate}) AND j.state IN ('QUEUED','RUNNING')
          AND NOT EXISTS(SELECT 1 FROM app_state WHERE name='tag-scan-held:'||j.job_id)
        ORDER BY j.job_id
    """)).all()


def _legacy_copies(root, retained, candidates):
    # Each pair is canonical and belongs exclusively to this cleanup scope.
    # An already converted row may still have a redundant loose file from a retry.
    planned = {}
    for row in retained:
        loose = f"tag-predictions/{row.checksum}.json"
        if not _PREDICTION.fullmatch(loose) or loose not in candidates:
            continue
        if row.output_ref not in {loose, loose + ".zst"}:
            continue
        size = _size(root / loose)
        if 8192 <= size <= MAX_RECORD_BYTES:
            planned[loose] = size
    return planned


def plan_cleanup(c, tx, library_id, kind):
    db = tx.connection
    library = db.execute(text("""
        SELECT library_id, display_name, revision FROM libraries
        WHERE (:id='all' OR library_id=:id) AND retired_at IS NULL ORDER BY library_id
    """), {"id": library_id}).all()
    if not library and library_id != "all":
        raise PVIError("LIBRARY_NOT_FOUND", "找不到此合集。", 404)
    ownership = db.execute(text("""
        SELECT a.asset_id, a.sha256, EXISTS (
            SELECT 1 FROM asset_files other JOIN libraries l USING(library_id)
            WHERE :id<>'all' AND other.asset_id=a.asset_id AND l.retired_at IS NULL AND other.library_id<>:id
              AND other.error_code IS NOT 'COLLECTION_MISSING_CLEANED'
        ) AS shared
        FROM assets a WHERE a.retired_at IS NULL AND a.asset_id IN (
            SELECT f.asset_id FROM asset_files f JOIN libraries l USING(library_id)
            WHERE (:id='all' OR f.library_id=:id) AND l.retired_at IS NULL
              AND f.error_code IS NOT 'COLLECTION_MISSING_CLEANED'
        ) ORDER BY a.asset_id
    """), {"id": library_id}).all()
    exclusive = [row.asset_id for row in ownership if not row.shared]
    args = {"ids": json.dumps(exclusive)}
    busy = [] if kind == "previews" else _busy(db, kind)
    if kind == "previews":
        affected = sorted({row.sha256 for row in ownership if not row.shared})
        records = c.assets.files.renditions.cache_pairs(set(affected))
        view = {"preview_entries": len(records), "preview_bytes": sum(row[3] + row[4] for row in records)}
        revision = c.store.revision(tx)
        removable = []
    elif kind == "people":
        records = db.execute(text("""
            SELECT s.asset_id, s.job_id, count(p.id) FROM people_scans s
            LEFT JOIN people_faces p USING(asset_id)
            WHERE s.asset_id IN (SELECT value FROM json_each(:ids))
            GROUP BY s.asset_id ORDER BY s.asset_id
        """), args).all()
        affected = [asset for asset, _, _ in records]
        view = {"scanned_assets": len(records), "face_count": sum(n for _, _, n in records)}
        revision = db.execute(text("SELECT revision FROM people_index")).scalar_one()
        retained = []
        removable = []
    else:
        # Source generations and runs can retain frozen references even after
        # assignments are cleared. Only reclaim standalone, unreferenced files.
        published = db.execute(text("""
            SELECT EXISTS(SELECT 1 FROM tag_projection_builds)
                OR EXISTS(SELECT 1 FROM tag_source_builds)
        """)).scalar_one()
        records = db.execute(text("""
            SELECT p.prediction_id,p.asset_id,p.fingerprint,p.output_ref,p.execution_recipe_id,
                EXISTS(SELECT 1 FROM tag_run_prediction_refs r WHERE r.prediction_id=p.prediction_id),
                EXISTS(SELECT 1 FROM tag_raw_observations r WHERE r.prediction_id=p.prediction_id),p.checksum
            FROM tag_prediction_artifacts p
            WHERE p.asset_id IN (SELECT value FROM json_each(:ids)) ORDER BY p.prediction_id
        """), args).all()
        affected = sorted({r.asset_id for r in records})
        cleared = set(db.execute(text("""
            SELECT ids.value FROM json_each(:ids) ids WHERE EXISTS(
                SELECT 1 FROM app_state WHERE name=:prefix||ids.value
            ) AND NOT EXISTS(
                SELECT 1 FROM tag_prediction_assignments WHERE asset_id=ids.value AND state='READY'
            )
        """), {"ids": json.dumps(affected), "prefix": COLLECTION_RESET_PREFIX}).scalars())
        affected = sorted(set(affected) - cleared)
        index_pending = bool(cleared and db.execute(text("""
            SELECT EXISTS(
                SELECT 1 FROM tag_source_active a JOIN tag_projections p USING(projection_id)
                JOIN json_each(:ids) ids JOIN app_state s ON s.name=:prefix||ids.value
                WHERE CAST(s.value AS INTEGER)>p.prediction_revision
            )
        """), {"ids": json.dumps(sorted(cleared)), "prefix": COLLECTION_RESET_PREFIX}).scalar())
        revision = c.store.revision(tx, "prediction")
        retained, removable = [], []
        for row in records:
            if published or row[4] or row[5] or row[6] or not _PREDICTION.fullmatch(row.output_ref):
                retained.append(row)
            else:
                removable.append(row)
        seeds = {row.checksum for row in retained}
        shared_checksums = set(db.execute(text("""
            SELECT DISTINCT p.checksum FROM tag_prediction_artifacts p
            WHERE p.checksum IN (SELECT value FROM json_each(:checksums))
              AND p.asset_id NOT IN (SELECT value FROM json_each(:ids))
        """), args | {"checksums": json.dumps(sorted(seeds))}).scalars())
        candidates = {f"tag-predictions/{digest}.json" for digest in seeds - shared_checksums}
        legacy = _legacy_copies(Path(c.settings.data_dir), retained, candidates)
        view = {"tagged_assets": len(affected), "retained_results": len(retained), "removable_results": len(removable),
                "legacy_files": len(legacy), "legacy_bytes": sum(legacy.values()), "index_pending": index_pending}
    view.update(
        library="所有合集" if library_id == "all" else library[0].display_name,
        collection_count=len(library),
        shared_assets=sum(row.shared for row in ownership),
        blocked=bool(busy),
    )
    stamp = checksum([
        c.store.epoch(tx), library_id, kind, [list(row) for row in library], view, [list(r) for r in records],
        [list(r) for r in busy], revision, legacy if kind == "tags" else None,
    ])
    return view, stamp, affected, records, removable, legacy if kind == "tags" else {}


def _compact_legacy_predictions(c, tx, records, legacy):
    """Write and verify replacements before retargeting stored prediction rows."""
    if not legacy:
        return {}, 0
    folder = Path(c.settings.data_dir) / "tag-predictions"
    by_ref = defaultdict(list)
    for row in records:
        if row.output_ref in legacy:
            by_ref[row.output_ref].append(row.prediction_id)
    candidates = {}
    saved_bytes = 0
    with directory_guard(folder):
        for ref, size in legacy.items():
            old = folder / Path(ref).name
            dest = old.with_suffix(".json.zst")
            digest = old.stem
            if has_link(old) or has_link(dest):
                continue
            added = False
            try:
                with old.open("rb") as stream:
                    raw = stream.read(MAX_RECORD_BYTES + 1)
                if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
                    continue
                if dest.exists():
                    if read_frame(dest, digest) != raw:
                        continue
                else:
                    encoded, suffix = encode_output(raw)
                    if suffix != ".json.zst":
                        continue
                    pending = folder / (digest + "." + uid() + ".tmp")
                    try:
                        with pending.open("xb") as stream:
                            stream.write(encoded)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(pending, dest)
                    finally:
                        pending.unlink(missing_ok=True)
                    if read_frame(dest, digest) != raw:
                        continue
                    added = True
                compressed_size = dest.stat().st_size
                if compressed_size >= size:
                    continue
            except (OSError, ValueError, ImportError):
                continue
            if by_ref[ref]:
                tx.connection.execute(text("""
                    UPDATE tag_prediction_artifacts SET output_ref=:new
                    WHERE output_ref=:old AND checksum=:digest
                      AND prediction_id IN (SELECT value FROM json_each(:ids))
                """), {"old": ref, "new": ref + ".zst", "digest": digest, "ids": json.dumps(by_ref[ref])})
            candidates[ref] = size
            if added:
                saved_bytes += compressed_size
    return candidates, saved_bytes


def apply_cleanup(c, tx, library_id, kind, expected):
    view, stamp, affected, records, removable, legacy = plan_cleanup(c, tx, library_id, kind)
    if stamp != expected:
        raise PVIError("COLLECTION_PREVIEW_STALE", "合集数据已变化，请重新预览。", 409)
    if view["blocked"]:
        raise PVIError("COLLECTION_SCAN_BUSY", "相关扫描或索引任务仍在排队或运行。请等任务结束。", 409)
    if kind == "previews":
        released = c.assets.files.renditions.clear_pairs(set(affected), records) if records else 0
        return dict(view, released_bytes=released)
    projection_job = None
    files = []
    reclaim_sizes = {}
    added_compressed_bytes = 0
    compacted_files = 0
    if affected and kind == "people":
        remove_observations(tx, set(affected))
    elif kind == "tags" and (affected or legacy or removable or view["index_pending"]):
        db = tx.connection
        by_fingerprint = {}
        for profile, fingerprint in db.execute(text("SELECT profile_id, fingerprint FROM tag_prediction_profiles")):
            by_fingerprint.setdefault(fingerprint, []).append(profile)
        active_assets = set(affected)
        for asset, fingerprint in {(r.asset_id, r.fingerprint) for r in records if r.asset_id in active_assets}:
            for profile in by_fingerprint.get(fingerprint, ()):
                c.tags.assignment(tx, profile, asset, "STALE", "COLLECTION_PREDICTIONS_CLEARED")
        if removable:
            db.execute(text("""
                DELETE FROM tag_prediction_artifacts WHERE prediction_id IN (SELECT value FROM json_each(:ids))
            """), {"ids": json.dumps([r.prediction_id for r in removable])})
            files = sorted({r.output_ref for r in removable})
            root = Path(c.settings.data_dir)
            reclaim_sizes.update({ref: _size(root / ref) for ref in files})
        compacted, added_compressed_bytes = _compact_legacy_predictions(c, tx, records, legacy)
        compacted_files = len(compacted)
        files.extend(ref for ref in compacted if ref not in reclaim_sizes)
        reclaim_sizes.update(compacted)
        if affected:
            revision = c.store.bump(tx, "prediction")
            db.execute(text("""
                INSERT INTO app_state(name,value)
                SELECT :prefix||value, :revision FROM json_each(:assets) WHERE value IS NOT NULL
                ON CONFLICT(name) DO UPDATE SET value=excluded.value
            """), {"prefix": COLLECTION_RESET_PREFIX, "revision": str(revision), "assets": json.dumps(affected)})
        if (affected or view["index_pending"]) and c.tag_governance.active(tx)["projection_id"]:
            projection_job = c.tag_projection.rebuild(tx, purpose="collection_tag_cleanup")["job_id"]
    return dict(view, projection_job=projection_job, reclaim_files=files, reclaim_sizes=reclaim_sizes,
                compacted_files=compacted_files, added_compressed_bytes=added_compressed_bytes,
                **({"cleanup_operation": uid()} if kind == "tags" else {}))


def reclaim_loose_predictions(c, references, expected_sizes=None):
    """After commit, remove files only while unreferenced and no tag task can recreate them."""
    if not references:
        return 0
    root = Path(c.settings.data_dir) / "tag-predictions"
    released = 0
    with c.store.write() as tx:
        if tx.connection.execute(text("""
            SELECT 1 FROM jobs WHERE state='RUNNING' AND (
                kind LIKE 'workflows.tags.%' AND kind NOT IN ('workflows.tags.project','workflows.tags.source_set_build')
                OR kind IN ('workflows.library_ingest','workflows.scoped_ingest')
            ) LIMIT 1
        """)).scalar():
            return 0
        with directory_guard(root):
            for reference in references:
                if not _PREDICTION.fullmatch(reference) or tx.connection.execute(text("""
                    SELECT 1 FROM tag_prediction_artifacts WHERE output_ref=:ref LIMIT 1
                """), {"ref": reference}).scalar():
                    continue
                path = root / Path(reference).name
                try:
                    if not has_link(path):
                        size = path.stat().st_size
                        if expected_sizes is not None and size != expected_sizes.get(reference, size):
                            continue
                        path.unlink()
                        released += size
                except FileNotFoundError:
                    released += (expected_sizes or {}).get(reference, 0)
                except OSError:
                    continue
    return released
