"""Measure stored files referenced by one collection without opening originals."""

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from sqlalchemy import text

from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link
from pvi_core.vision.prediction_storage import PACK_REF, PACK_ROOT, PredictionPack

_DIGEST = r"[a-f0-9]{64}"
_THUMBNAIL = re.compile(rf"thumb-v1-[0-9]{{2,4}}/{_DIGEST}\.(?:png|webp)")
_PREDICTION = re.compile(rf"tag-predictions/{_DIGEST}\.json(?:\.zst)?")
_CACHE_MANIFEST = re.compile(rf"{_DIGEST}\.json")


def _size(path):
    try:
        return path.stat().st_size if not has_link(path) and path.is_file() else 0
    except OSError:
        # Cache eviction and prediction compaction can race this read.
        return 0


def _preview_bytes(folder, asset_hashes):
    if not asset_hashes or has_link(folder) or not folder.is_dir():
        return 0
    count = 0
    for manifest in folder.glob("*.json"):
        if not _CACHE_MANIFEST.fullmatch(manifest.name):
            continue
        manifest_bytes = _size(manifest)
        if not 0 < manifest_bytes <= 16384:
            continue
        try:
            with manifest.open("rb") as stream:
                data = json.loads(stream.read(16385))["data"]
            if data["asset_sha256"] not in asset_hashes:
                continue
            content = data["file"]
            if not re.fullmatch(rf"{manifest.stem}-{_DIGEST}\.bin", content):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        content_bytes = _size(folder / content)
        if content_bytes:
            count += manifest_bytes + content_bytes
    return count


def _prediction_bytes(root, references):
    count = 0
    packs = defaultdict(set)
    for reference in references:
        if _PREDICTION.fullmatch(reference):
            count += _size(root / reference)
        elif match := PACK_REF.fullmatch(reference):
            packs[match[1]].add(match[2])
    for key, digests in packs.items():
        folder = root / PACK_ROOT / key
        if has_link(folder / "index.sqlite3"):
            continue
        try:
            with closing(PredictionPack(folder)) as pack:
                shards = {}
                for digest in digests:
                    frame = pack.index.execute(
                        "SELECT shard, position, compressed_bytes FROM frames WHERE logical_sha256=?",
                        (digest,),
                    ).fetchone()
                    if frame is None:
                        continue
                    shard, position, length = frame
                    if shard not in shards:
                        shards[shard] = _size(folder / f"{shard:08d}.zst")
                    if 0 <= position and 0 < length and position + length <= shards[shard]:
                        count += length
        except (OSError, ValueError, sqlite3.Error):
            continue
    return count


def collection_storage(container, library_id=None):
    """Read a catalog snapshot, then inspect its managed artifacts outside the transaction."""
    with container.store.read() as tx:
        connection = tx.connection
        params = {"library_id": library_id}
        if library_id is not None and not connection.execute(text("""
            SELECT 1 FROM libraries WHERE library_id=:library_id AND retired_at IS NULL
        """), params).scalar():
            raise PVIError("LIBRARY_NOT_FOUND", "找不到此合集。", 404)
        original_bytes = connection.execute(text("""
            SELECT coalesce(sum(size), 0) FROM asset_files
            WHERE (:library_id IS NULL OR library_id=:library_id) AND (
                status='AVAILABLE' OR (status='DISABLED' AND status_before_disable='AVAILABLE')
            )
        """), params).scalar_one()
        asset_ids = """SELECT DISTINCT f.asset_id FROM asset_files f JOIN libraries l USING(library_id)
            WHERE l.retired_at IS NULL AND (:library_id IS NULL OR f.library_id=:library_id)
              AND f.asset_id IS NOT NULL AND f.error_code IS NOT 'COLLECTION_MISSING_CLEANED'
        """
        assets = connection.execute(text(f"""
            SELECT sha256, thumbnail_ref FROM assets
            WHERE asset_id IN ({asset_ids}) AND retired_at IS NULL
        """), params).all()
        predictions = connection.execute(text(f"""
            SELECT DISTINCT p.output_ref FROM tag_prediction_artifacts p
            JOIN assets a ON a.asset_id=p.asset_id
            WHERE a.asset_id IN ({asset_ids}) AND a.retired_at IS NULL
        """), params).scalars().all()
    root = Path(container.settings.data_dir)
    thumbnails = {ref for _, ref in assets if ref and _THUMBNAIL.fullmatch(ref)}
    return {
        "original_bytes": original_bytes,
        "thumbnail_bytes": sum(_size(root / "thumbnails" / ref) for ref in thumbnails),
        "preview_bytes": _preview_bytes(root / "renditions-cache", {sha for sha, _ in assets}),
        "tag_result_bytes": _prediction_bytes(root, predictions),
    }



def collection_scan_coverage(container):
    """Count cataloged images and current-scope scan receipts in one snapshot."""
    with container.store.read() as tx:
        db = tx.connection
        members = container.tags.sources.pointer(tx)["members"] if container.tags.enabled else []
        sources = [
            member | {
                "name": container.tags.sources.get(tx, member["source_id"])["model_family_key"],
                "fingerprint": container.tags.profile(tx, member["profile_id"])["fingerprint"],
            }
            for member in members
        ]
        coverage = db.execute(text("""
            WITH registered AS MATERIALIZED (
                SELECT DISTINCT f.library_id,f.asset_id
                FROM asset_files f JOIN libraries l USING(library_id) JOIN assets a USING(asset_id)
                WHERE l.retired_at IS NULL AND a.retired_at IS NULL
                AND (f.status='AVAILABLE' OR (f.status='DISABLED' AND f.status_before_disable='AVAILABLE'))
            ), source AS (
                SELECT json_extract(value,'$.profile_id') AS profile_id,
                       json_extract(value,'$.fingerprint') AS fingerprint
                FROM json_each(:sources)
            ), completed AS (
                SELECT r.library_id,r.asset_id,source.profile_id,
                       CASE WHEN p.prediction_id IS NOT NULL THEN 1
                            WHEN NOT EXISTS (
                                SELECT 1 FROM app_state WHERE name='tag-cleanup:'||r.asset_id
                            ) AND EXISTS (
                                SELECT 1 FROM tag_prediction_artifacts old
                                WHERE old.asset_id=r.asset_id AND old.fingerprint=source.fingerprint
                                  AND old.execution_recipe_id IS NULL
                            ) THEN 1 ELSE 0 END AS ready
                FROM registered r CROSS JOIN source
                LEFT JOIN tag_prediction_assignments a ON a.profile_id=source.profile_id
                    AND a.asset_id=r.asset_id AND a.state='READY'
                LEFT JOIN tag_prediction_artifacts p ON p.prediction_id=a.prediction_id
                    AND p.asset_id=r.asset_id AND p.fingerprint=source.fingerprint
            ), model_counts AS (
                SELECT library_id,profile_id,sum(ready) AS completed
                FROM completed GROUP BY library_id,profile_id
            ), all_models AS (
                SELECT library_id,asset_id FROM completed GROUP BY library_id,asset_id HAVING min(ready)=1
            )
, visible_assets AS (
                SELECT DISTINCT r.asset_id FROM registered r JOIN libraries l USING(library_id) WHERE l.enabled=1
            ), visible_tags AS (
                SELECT DISTINCT m.asset_id FROM all_models m JOIN libraries l USING(library_id) WHERE l.enabled=1
            )
            SELECT l.library_id, count(r.asset_id) AS total, count(s.asset_id) AS people_completed,
                   (SELECT count(*) FROM all_models m WHERE m.library_id=l.library_id) AS tags_completed,
                   (SELECT count(*) FROM visible_assets) AS overview_total,
                   (SELECT count(*) FROM visible_assets JOIN people_scans USING(asset_id)) AS overview_people,
                   (SELECT count(*) FROM visible_tags) AS overview_tags,
                   (SELECT json_group_object(profile_id,completed) FROM model_counts m
                    WHERE m.library_id=l.library_id) AS model_counts
            FROM libraries l LEFT JOIN registered r USING(library_id)
            LEFT JOIN people_scans s USING(asset_id)
            WHERE l.retired_at IS NULL GROUP BY l.library_id
        """), {"sources": json.dumps(sources)}).mappings().all()
    overview = coverage[0] if coverage else {}
    return {"overview": {
        "total": overview.get("overview_total", 0),
        "people_completed": overview.get("overview_people", 0),
        "tags_completed": overview.get("overview_tags", 0),
        "tags_available": bool(sources),
    }, "items": [
        {key: row[key] for key in ("library_id", "total", "people_completed", "tags_completed")} |
        {"models": [
            {"source_id": model["source_id"], "name": model["name"],
             "completed": json.loads(row["model_counts"]).get(model["profile_id"], 0)}
            for model in sources
        ]}
        for row in coverage
    ]}
