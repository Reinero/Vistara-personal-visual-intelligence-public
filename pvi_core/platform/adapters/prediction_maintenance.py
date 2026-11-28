"""Repack immutable prediction payloads under the caller's offline maintenance lock."""

import hashlib
import os
from contextlib import closing

from sqlalchemy import text

from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import has_link
from pvi_core.vision.adapters.prediction_pack import PACK_ROOT, PredictionPackReaders, build_pack

LOOSE = "output_ref='tag-predictions/'||checksum||'.json'"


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
                f"SELECT DISTINCT output_ref FROM tag_prediction_artifacts WHERE {LOOSE} ORDER BY output_ref"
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


def unpack_predictions(store, data_dir):
    store.check_schema()
    root = data_dir / "tag-predictions"
    if has_link(root):
        raise PVIError("INVALID_ARTIFACT_PATH", "预测目录不能包含链接。", 409)
    prefix = PACK_ROOT + "/%"
    with store.read() as tx, closing(PredictionPackReaders(data_dir)) as packs:
        rows = tx.connection.execute(
            text(
                "SELECT DISTINCT output_ref,checksum FROM tag_prediction_artifacts WHERE output_ref LIKE :prefix"
            ),
            {"prefix": prefix},
        )
        for ref, digest in rows:
            raw = packs.read(ref, digest)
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
                "WHERE output_ref LIKE :prefix"
            ),
            {"prefix": prefix},
        ).rowcount
    return {"predictions": updated}
