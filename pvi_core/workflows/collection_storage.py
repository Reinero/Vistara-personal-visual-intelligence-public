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


def collection_storage(container, library_id):
    """Read a catalog snapshot, then inspect its managed artifacts outside the transaction."""
    with container.store.read() as tx:
        connection = tx.connection
        params = {"library_id": library_id}
        if not connection.execute(text("""
            SELECT 1 FROM libraries WHERE library_id=:library_id AND retired_at IS NULL
        """), params).scalar():
            raise PVIError("LIBRARY_NOT_FOUND", "找不到此合集。", 404)
        original_bytes = connection.execute(text("""
            SELECT coalesce(sum(size), 0) FROM asset_files
            WHERE library_id=:library_id AND (
                status='AVAILABLE' OR (status='DISABLED' AND status_before_disable='AVAILABLE')
            )
        """), params).scalar_one()
        asset_ids = """SELECT DISTINCT asset_id FROM asset_files
            WHERE library_id=:library_id AND asset_id IS NOT NULL AND error_code IS NOT 'COLLECTION_MISSING_CLEANED'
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
