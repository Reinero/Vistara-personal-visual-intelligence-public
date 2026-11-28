import hashlib
import io
import os

from sqlalchemy import text

from pvi_core.kernel.types import PVIError, now, uid


class VectorCache:
    def __init__(self, store, data_dir):
        self.store, self.root = store, data_dir / "embeddings"

    def read(self, asset_id, fingerprint):
        import numpy as np

        with self.store.read() as tx:
            row = (
                tx.connection.execute(
                    text("SELECT * FROM embeddings WHERE asset_id=:a AND encoder_fingerprint=:f"),
                    {"a": asset_id, "f": fingerprint},
                )
                .mappings()
                .first()
            )
        if not row:
            return None
        p = (self.root / row["vector_ref"]).resolve()
        if not p.is_relative_to(self.root.resolve()):
            return None
        try:
            raw = p.read_bytes()
            if hashlib.sha256(raw).hexdigest() != row["checksum"]:
                return None
            v = np.load(io.BytesIO(raw), allow_pickle=False)
            if (
                v.shape != (row["dimension"],)
                or not np.isfinite(v).all()
                or abs(float(np.linalg.norm(v)) - 1) > 0.001
            ):
                return None
            return v
        except (OSError, ValueError):
            return None

    def save(self, tx, asset_id, encoder, vector):
        import numpy as np

        vector = np.asarray(vector, dtype=np.float32)
        if (
            vector.shape != (encoder.dimension,)
            or not np.isfinite(vector).all()
            or abs(float(np.linalg.norm(vector)) - 1) > 0.001
        ):
            raise PVIError("INVALID_EMBEDDING", "Invalid cached vector", 409)
        buffer = io.BytesIO()
        np.save(buffer, vector, allow_pickle=False)
        raw = buffer.getvalue()
        digest = hashlib.sha256(raw).hexdigest()
        ref = f"{encoder.fingerprint}/{asset_id}-{digest}.npy"
        dest = self.root / ref
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(f".{uid()}.tmp")
        try:
            with tmp.open("wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        tx.connection.execute(
            text("""INSERT INTO embeddings VALUES(:a,:f,:d,:v,:c,:t)
        ON CONFLICT(asset_id,encoder_fingerprint) DO UPDATE SET dimension=:d,vector_ref=:v,checksum=:c,computed_at=:t"""),
            {
                "a": asset_id,
                "f": encoder.fingerprint,
                "d": encoder.dimension,
                "v": ref,
                "c": digest,
                "t": now(),
            },
        )
