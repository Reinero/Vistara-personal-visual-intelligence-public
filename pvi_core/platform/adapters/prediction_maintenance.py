"""Repack immutable prediction payloads under the caller's offline maintenance lock."""

import hashlib
import json
import os
import time
from contextlib import closing

from sqlalchemy import text

from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.vision.prediction_storage import PACK_ROOT, PredictionPackReaders, build_pack, read_frame

LOOSE = "output_ref IN ('tag-predictions/'||checksum||'.json', 'tag-predictions/'||checksum||'.json.zst')"


def pack_predictions(store, data_dir, shard_mib):
    store.check_schema()
    root = data_dir / PACK_ROOT
    if has_link(root):
        raise PVIError("INVALID_ARTIFACT_PATH", "预测分片目录不能包含链接。", 409)
    generation = uid().replace("-", "")
    with store.read() as tx:
        total = tx.connection.execute(
            text(f"SELECT count(*) FROM tag_prediction_artifacts WHERE {LOOSE}")
        ).scalar_one()
        if not total:
            return {"predictions": 0}
        inputs = tx.connection.execute(
            text(
                f"SELECT MIN(output_ref) FROM tag_prediction_artifacts WHERE {LOOSE} GROUP BY checksum ORDER BY checksum"
            )
        ).scalars()
        result = build_pack(root / generation, (data_dir / path for path in inputs), shard_mib * 1024**2)
    with store.write() as tx:
        updated = tx.connection.execute(
            text(f"UPDATE tag_prediction_artifacts SET output_ref=:prefix||checksum||'.json' WHERE {LOOSE}"),
            {"prefix": f"{PACK_ROOT}/{generation}/"},
        ).rowcount
        if updated != total:
            raise PVIError("GENERATION_CHANGED", "预测引用在迁移时发生变化。", 409)
    return result | {"predictions": total, "generation": generation}


def reclaim_packed_sources(store, data_dir):
    """Remove only verified redundant source files under the offline maintenance lock."""
    root = data_dir / "tag-predictions"
    if has_link(root):
        raise PVIError("INVALID_ARTIFACT_PATH", "预测目录不能包含链接。", 409)

    removed = reclaimed = 0
    with store.read() as tx, closing(PredictionPackReaders(data_dir)) as packs:
        rows = tx.connection.execute(text(
            "SELECT DISTINCT p.output_ref,p.checksum FROM tag_prediction_artifacts p "
            "WHERE p.output_ref LIKE :prefix AND NOT EXISTS "
            "(SELECT 1 FROM tag_prediction_artifacts q WHERE q.checksum=p.checksum "
            "AND q.output_ref IN ('tag-predictions/'||p.checksum||'.json',"
            "'tag-predictions/'||p.checksum||'.json.zst'))"
        ), {"prefix": PACK_ROOT + "/%"})
        for ref, digest in rows:
            raw = packs.read(ref, digest)
            for suffix in (".json", ".json.zst"):
                path = root / (digest + suffix)
                if has_link(path):
                    raise PVIError("INVALID_ARTIFACT_PATH", "预测工件路径异常", 409)
                if not path.exists():
                    continue
                source = read_frame(path, digest) if suffix.endswith(".zst") else path.read_bytes()
                if source != raw:
                    raise PVIError("TAG_ARTIFACT_INVALID", "原始预测和分片内容不一致", 409)
                size = path.stat().st_size
                path.unlink()
                removed += 1
                reclaimed += size
    return {"removed_sources": removed, "reclaimed_bytes": reclaimed}


def unpack_predictions(store, data_dir):
    store.check_schema()
    root = data_dir / "tag-predictions"
    if has_link(root):
        raise PVIError("INVALID_ARTIFACT_PATH", "预测目录不能包含链接。", 409)
    prefix = PACK_ROOT + "/%"
    with store.read() as tx, closing(PredictionPackReaders(data_dir)) as packs:
        rows = tx.connection.execute(
            text(
                "SELECT DISTINCT output_ref,checksum FROM tag_prediction_artifacts WHERE output_ref LIKE :prefix "
                "OR output_ref='tag-predictions/'||checksum||'.json.zst'"
            ),
            {"prefix": prefix},
        )
        for ref, digest in rows:
            if ref.startswith(PACK_ROOT + "/"):
                raw = packs.read(ref, digest)
            else:
                frame = data_dir / ref
                if frame.resolve() != frame.absolute() or has_link(frame):
                    raise PVIError("INVALID_ARTIFACT_PATH", "预测文件路径异常", 409)
                raw = read_frame(frame, digest)
            destination = root / (digest + ".json")
            if has_link(destination):
                raise PVIError("INVALID_ARTIFACT_PATH", "预测文件不能包含链接。", 409)
            if destination.exists():
                with destination.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise PVIError("TAG_ARTIFACT_INVALID", "保留的明文预测摘要不匹配。", 409)
            else:
                pending = destination.with_suffix("." + uid() + ".tmp")
                try:
                    with pending.open("xb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    pending.replace(destination)
                finally:
                    pending.unlink(missing_ok=True)
    with store.write() as tx:
        updated = tx.connection.execute(
            text(
                "UPDATE tag_prediction_artifacts SET output_ref='tag-predictions/'||checksum||'.json' "
                "WHERE output_ref LIKE :prefix OR output_ref='tag-predictions/'||checksum||'.json.zst'"
            ),
            {"prefix": prefix},
        ).rowcount
    return {"predictions": updated}

def _remove_obsolete_thumbnail(path):
    if has_link(path):
        raise PVIError("INVALID_ARTIFACT_PATH", "缩略图路径异常", 409)
    try:
        path.unlink(missing_ok=True)
    except PermissionError as exc:
        if getattr(exc, "winerror", None) in {5, 32, 33}:
            return False
        raise
    return True


def _thumbnail_refs(tx, job_id, retry_parent, item_keys):
    scope = ""
    if job_id is not None:
        scope = " AND a.asset_id IN (SELECT asset_id FROM job_items WHERE job_id=:job AND state='SUCCEEDED')"
    if retry_parent is not None:
        scope += """ AND a.asset_id IN (
            SELECT fresh.asset_id FROM job_items fresh
            WHERE fresh.job_id=:job AND fresh.state='SUCCEEDED'
              AND NOT EXISTS(SELECT 1 FROM job_items old WHERE old.job_id=:retry
                  AND old.item_key=fresh.item_key AND old.state='SUCCEEDED'))"""
    params = {"job": job_id, "retry": retry_parent}
    if item_keys is not None:
        scope += """ AND a.asset_id IN (SELECT asset_id FROM job_items WHERE job_id=:job
                    AND item_key IN (SELECT value FROM json_each(:keys)))"""
        params["keys"] = json.dumps(item_keys)
    refs = tx.connection.execute(
        text("SELECT DISTINCT a.thumbnail_ref FROM assets a WHERE a.thumbnail_ref LIKE '%.png'" + scope),
        params,
    ).scalars().all()
    prior = tx.connection.execute(
        text("""SELECT DISTINCT a.thumbnail_ref FROM assets a WHERE a.thumbnail_ref LIKE '%.webp'
            AND NOT EXISTS (SELECT 1 FROM assets old
                         WHERE old.thumbnail_ref=substr(a.thumbnail_ref,1,length(a.thumbnail_ref)-5)||'.png')"""
             + scope),
        params,
    ).scalars().all()
    return refs, prior


def compact_thumbnails(store, data_dir, *, job_id=None, keep_going=None, retry_parent=None, item_keys=None):
    """Convert referenced PNGs one at a time under offline or worker ownership."""
    import io
    import re

    from PIL import Image

    count = before = after = external_skipped = 0
    pending_cleanup = []
    root = data_dir / "thumbnails"
    indexed_slice = job_id is not None and item_keys is not None and retry_parent is None
    with store.read() as tx:
        if indexed_slice:
            # Start at the small list of item keys. The job has many more
            # success rows, and the asset table can contain other collections.
            refs = tx.connection.execute(text("""
                SELECT DISTINCT a.thumbnail_ref
                FROM json_each(:keys) k
                CROSS JOIN job_items i ON i.job_id=:job AND i.item_key=k.value
                JOIN assets a ON a.asset_id=i.asset_id
                WHERE i.state='SUCCEEDED' AND a.thumbnail_ref IS NOT NULL
            """), {"job": job_id, "keys": json.dumps(item_keys)}).scalars().all()
            prior = [ref for ref in refs if ref.endswith(".webp")]
            refs = [ref for ref in refs if ref.endswith(".png")]
        else:
            refs, prior = _thumbnail_refs(tx, job_id, retry_parent, item_keys)
    for ref in prior:
        if re.fullmatch(r"thumb-v1-[0-9]{2,4}/[a-f0-9]{64}\.webp", ref):
            replacement = root / ref
            previous = replacement.with_suffix(".png")
            if not has_link(replacement) and replacement.is_file() and previous.is_file():
                if indexed_slice:
                    with store.read() as tx:
                        still_referenced = tx.connection.execute(
                            text("SELECT 1 FROM assets WHERE thumbnail_ref=:ref LIMIT 1"),
                            {"ref": previous.relative_to(root).as_posix()},
                        ).scalar()
                    if still_referenced:
                        continue
                pending_cleanup.append(previous)
    for ref in refs:
        if keep_going is not None and not keep_going():
            break
        if ref.startswith("digikam-v1-"):
            external_skipped += 1
            continue
        if not re.fullmatch(r"thumb-v1-[0-9]{2,4}/[a-f0-9]{64}\.png", ref):
            continue
        source = root / ref
        if source.resolve() != source.absolute() or has_link(source):
            raise PVIError("INVALID_ARTIFACT_PATH", "缩略图路径异常", 409)
        if not source.is_file():
            continue
        with directory_guard(source.parent):
            old = source.read_bytes()
            with Image.open(io.BytesIO(old)) as image:
                output = io.BytesIO()
                image.save(output, "WEBP", lossless=True, exact=True, method=3,
                           icc_profile=image.info.get("icc_profile", b""))
                encoded = output.getvalue()
                if len(encoded) >= len(old):
                    continue
                with Image.open(io.BytesIO(encoded)) as decoded:
                    if image.convert("RGBA").tobytes() != decoded.convert("RGBA").tobytes():
                        raise ValueError("Lossless thumbnail verification failed")
            dest = source.with_suffix(".webp")
            if has_link(dest):
                raise PVIError("INVALID_ARTIFACT_PATH", "缩略图路径异常", 409)
            pending = source.with_suffix("." + uid() + ".tmp")
            try:
                with pending.open("xb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(pending, dest)
            finally:
                pending.unlink(missing_ok=True)
            with store.write() as tx:
                tx.connection.execute(text("UPDATE assets SET thumbnail_ref=:new WHERE thumbnail_ref=:old"),
                                      {"new": dest.relative_to(root).as_posix(), "old": ref})
            if not _remove_obsolete_thumbnail(source):
                pending_cleanup.append(source)
            count += 1
            before += len(old)
            after += len(encoded)
    # References already point at verified WebP files. A reader with a Windows
    # non-delete-sharing handle can keep the old, unreferenced PNG alive briefly.
    for delay in (0, 0.025, 0.1, 0.25):
        if not pending_cleanup or (keep_going is not None and not keep_going()):
            break
        if delay:
            time.sleep(delay)
        remaining = []
        for path in pending_cleanup:
            with directory_guard(path.parent):
                if not _remove_obsolete_thumbnail(path):
                    remaining.append(path)
        pending_cleanup = remaining
    return {"converted": count, "source_bytes": before, "retained_bytes": after,
            **({"external_skipped": external_skipped} if indexed_slice else {}),
            "cleanup_pending": len(pending_cleanup)}
