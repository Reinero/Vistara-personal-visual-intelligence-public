"""Clear selected scan results while preserving shared assets and frozen provenance."""

import json
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.tag_types import checksum
from pvi_core.kernel.types import PVIError
from pvi_core.people.retirement import remove_observations
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.workflows.collection_storage import _PREDICTION


def _busy(connection, kind):
    predicate = (
        "kind LIKE 'workflows.tags.%' OR kind IN ('workflows.library_ingest','workflows.scoped_ingest')"
        if kind == "tags" else "kind LIKE 'people.%'"
    )
    return connection.execute(text(f"""
        SELECT job_id, state FROM jobs WHERE ({predicate}) AND state IN ('QUEUED','RUNNING') ORDER BY job_id
    """)).all()


def plan_cleanup(c, tx, library_id, kind):
    db = tx.connection
    library = db.execute(text("""
        SELECT display_name, revision FROM libraries WHERE library_id=:id AND retired_at IS NULL
    """), {"id": library_id}).one_or_none()
    if library is None:
        raise PVIError("LIBRARY_NOT_FOUND", "找不到此合集。", 404)
    ownership = db.execute(text("""
        SELECT a.asset_id, a.sha256, EXISTS (
            SELECT 1 FROM asset_files other JOIN libraries l USING(library_id)
            WHERE other.asset_id=a.asset_id AND l.retired_at IS NULL AND other.library_id<>:id
        ) AS shared
        FROM assets a WHERE a.retired_at IS NULL AND a.asset_id IN (
            SELECT asset_id FROM asset_files WHERE library_id=:id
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
                EXISTS(SELECT 1 FROM tag_raw_observations r WHERE r.prediction_id=p.prediction_id)
            FROM tag_prediction_artifacts p
            WHERE p.asset_id IN (SELECT value FROM json_each(:ids)) ORDER BY p.prediction_id
        """), args).all()
        affected = sorted({r.asset_id for r in records})
        revision = c.store.revision(tx, "prediction")
        retained, removable = [], []
        for row in records:
            if published or row[4] or row[5] or row[6] or not _PREDICTION.fullmatch(row.output_ref):
                retained.append(row)
            else:
                removable.append(row)
        view = {"tagged_assets": len(affected), "retained_results": len(retained), "removable_results": len(removable)}
    view.update(
        library=library.display_name,
        shared_assets=sum(row.shared for row in ownership),
        blocked=bool(busy),
    )
    stamp = checksum([
        c.store.epoch(tx), library_id, kind, list(library), view, [list(r) for r in records],
        [list(r) for r in busy], revision,
    ])
    return view, stamp, affected, records, removable


def apply_cleanup(c, tx, library_id, kind, expected):
    view, stamp, affected, records, removable = plan_cleanup(c, tx, library_id, kind)
    if stamp != expected:
        raise PVIError("COLLECTION_PREVIEW_STALE", "合集数据已变化，请重新预览。", 409)
    if view["blocked"]:
        raise PVIError("COLLECTION_SCAN_BUSY", "相关扫描或索引任务仍在排队或运行。请等任务结束。", 409)
    if kind == "previews":
        released = c.assets.files.renditions.clear_pairs(set(affected), records) if records else 0
        return dict(view, released_bytes=released)
    projection_job = None
    files = []
    if affected and kind == "people":
        remove_observations(tx, set(affected))
    elif affected:
        db = tx.connection
        by_fingerprint = {}
        for profile, fingerprint in db.execute(text("SELECT profile_id, fingerprint FROM tag_prediction_profiles")):
            by_fingerprint.setdefault(fingerprint, []).append(profile)
        for asset, fingerprint in {(row.asset_id, row.fingerprint) for row in records}:
            for profile in by_fingerprint.get(fingerprint, ()):
                c.tags.assignment(tx, profile, asset, "STALE", "COLLECTION_PREDICTIONS_CLEARED")
        if removable:
            db.execute(text("""
                DELETE FROM tag_prediction_artifacts WHERE prediction_id IN (SELECT value FROM json_each(:ids))
            """), {"ids": json.dumps([r.prediction_id for r in removable])})
            files = sorted({r.output_ref for r in removable})
        c.store.bump(tx, "prediction")
        if c.tag_governance.active(tx)["projection_id"]:
            projection_job = c.tag_projection.rebuild(tx)["job_id"]
    return dict(view, projection_job=projection_job, reclaim_files=files)


def reclaim_loose_predictions(c, references):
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
                        path.unlink()
                        released += size
                except OSError:
                    continue
    return released
