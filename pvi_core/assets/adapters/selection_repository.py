from sqlalchemy import text

from pvi_core.assets.public import validate_selection_input
from pvi_core.kernel.fixed_selection import MAX_SNAPSHOT_BYTES, validate_snapshot
from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import PVIError, now


class SelectionRecords:
    def get(self, tx, identity):
        row = (
            tx.connection.execute(
                text("SELECT * FROM asset_selections WHERE selection_id=:i"), {"i": identity}
            )
            .mappings()
            .first()
        )
        require(row is not None, "SELECTION_NOT_FOUND", status=404)
        require(
            isinstance(row["input_json"], str) and len(row["input_json"].encode()) <= 2 * 1024**2,
            "SELECTION_CORRUPT",
        )
        require(
            type(row["revision"]) is int and row["revision"] >= 1 and row["cancel_requested"] in (0, 1),
            "SELECTION_CORRUPT",
        )
        try:
            data = validate_selection_input(checked(row["input_json"], row["input_checksum"]))
        except (PVIError, ValueError, TypeError) as exc:
            raise PVIError("SELECTION_CORRUPT", "固定选择输入损坏，请恢复有效备份", 409) from exc
        return dict(row) | {"input": data}

    def create(self, tx, identity, data, job_id):
        require(isinstance(identity, str) and 0 < len(identity) <= 128, "SELECTION_CORRUPT")
        encoded = canonical(data)
        require(len(encoded.encode()) <= 2 * 1024**2, "SELECTION_TOO_LARGE", status=413)
        tx.connection.execute(
            text(
                "INSERT INTO asset_selections(selection_id,input_json,input_checksum,job_id,created_at) VALUES(:i,:d,:h,:j,:t)"
            ),
            {"i": identity, "d": encoded, "h": checksum(data), "j": job_id, "t": now()},
        )

    def snapshot(self, tx, row):
        snap = (
            tx.connection.execute(
                text("SELECT * FROM asset_selection_snapshots WHERE selection_id=:i"),
                {"i": row["selection_id"]},
            )
            .mappings()
            .first()
        )
        if not snap:
            return None
        require(
            isinstance(snap["data_json"], str) and len(snap["data_json"].encode()) <= MAX_SNAPSHOT_BYTES,
            "SELECTION_CORRUPT",
        )
        try:
            data = validate_snapshot(
                checked(snap["data_json"], snap["checksum"]),
                row["selection_id"],
                row["input"],
                row["input_checksum"],
            )
        except (PVIError, ValueError, TypeError) as exc:
            raise PVIError("SELECTION_CORRUPT", "固定选择快照损坏，请恢复有效备份", 409) from exc
        require(
            len(data["items"]) == snap["item_count"]
            and data["ready_at"] == snap["ready_at"]
            and data["expires_at"] == snap["expires_at"],
            "SELECTION_CORRUPT",
        )
        return dict(snap) | {"data": data}

    def publish(self, tx, row, data):
        validate_snapshot(data, row["selection_id"], row["input"], row["input_checksum"])
        tx.connection.execute(
            text("INSERT INTO asset_selection_snapshots VALUES(:i,:d,:h,:n,:r,:e)"),
            {
                "i": row["selection_id"],
                "d": canonical(data),
                "h": checksum(data),
                "n": len(data["items"]),
                "r": data["ready_at"],
                "e": data["expires_at"],
            },
        )
        tx.connection.execute(
            text("UPDATE asset_selections SET revision=revision+1 WHERE selection_id=:i"),
            {"i": row["selection_id"]},
        )

    def cancel(self, tx, identity):
        tx.connection.execute(
            text("UPDATE asset_selections SET cancel_requested=1,revision=revision+1 WHERE selection_id=:i"),
            {"i": identity},
        )

    def claim(self, tx, owner, batch_id, digest, selection):
        tx.connection.execute(
            text(
                "INSERT INTO asset_selection_usage(selection_id,owner,batch_id,command_checksum,snapshot_checksum,accepted_selection_revision,created_at) VALUES(:s,:o,:b,:c,:h,:r,:t)"
            ),
            {
                "s": selection["selection_id"],
                "o": owner,
                "b": batch_id,
                "c": digest,
                "h": selection["snapshot_checksum"],
                "r": selection["revision"],
                "t": now(),
            },
        )
        tx.connection.execute(
            text("UPDATE asset_selections SET revision=revision+1 WHERE selection_id=:s"),
            {"s": selection["selection_id"]},
        )

    def usage(self, tx, identity):
        row = (
            tx.connection.execute(
                text(
                    "SELECT owner,batch_id,command_checksum,created_at FROM asset_selection_usage WHERE selection_id=:i"
                ),
                {"i": identity},
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    def list(self, tx):
        return [
            dict(r)
            for r in tx.connection.execute(
                text(
                    "SELECT selection_id,created_at,revision FROM asset_selections ORDER BY created_at DESC,selection_id DESC"
                )
            ).mappings()
        ]
