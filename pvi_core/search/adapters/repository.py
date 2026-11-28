from sqlalchemy import text

from pvi_core.kernel.types import PVIError, now


class SQLIndexes:
    def __init__(self, store):
        self.store = store

    def register(self, tx, manifest, ref, checksum, model_path):
        tx.connection.execute(
            text("INSERT INTO index_generations VALUES(:id,:f,:p,:r,:c,:n,:v,'READY',:t)"),
            {
                "id": manifest["generation_id"],
                "f": manifest["encoder_fingerprint"],
                "p": model_path,
                "r": ref,
                "c": checksum,
                "n": len(manifest["asset_ids"]),
                "v": manifest["catalog_revision"],
                "t": now(),
            },
        )

    def get(self, tx, identity):
        row = (
            tx.connection.execute(
                text("SELECT * FROM index_generations WHERE generation_id=:id"), {"id": identity}
            )
            .mappings()
            .first()
        )
        if not row:
            raise PVIError("INDEX_NOT_FOUND", "Index generation not found", 404)
        return dict(row)

    def list(self, tx):
        return [
            dict(r)
            for r in tx.connection.execute(
                text("SELECT * FROM index_generations ORDER BY created_at DESC")
            ).mappings()
        ]
