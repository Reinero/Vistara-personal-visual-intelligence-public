from sqlalchemy import text

from pvi_core.kernel.batch_organization import (
    read_attempt,
    read_batch,
    read_item,
    validate_attempt,
    validate_item,
)
from pvi_core.kernel.organization import read_event
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import now


class BatchRecords:
    def __init__(self, claim):
        self.claim = claim

    def batch(self, tx, identity):
        row = (
            tx.connection.execute(
                text("SELECT * FROM organization_batches WHERE batch_id=:i"), {"i": identity}
            )
            .mappings()
            .first()
        )
        require(row is not None, "ORGANIZATION_BATCH_NOT_FOUND", status=404)
        return read_batch(row)

    def attempts(self, tx, identity):
        rows = tx.connection.execute(
            text("SELECT * FROM organization_attempts WHERE batch_id=:i ORDER BY ordinal"), {"i": identity}
        ).mappings()
        return [read_attempt(r) for r in rows]

    def results(self, tx, identity):
        rows = tx.connection.execute(
            text(
                "SELECT r.* FROM organization_batch_items r LEFT JOIN organization_attempts a USING(attempt_id) WHERE r.batch_id=:i OR a.batch_id=:i ORDER BY a.ordinal,r.asset_id"
            ),
            {"i": identity},
        ).mappings()
        return [read_item(r) for r in rows]

    def event(self, tx, identity):
        row = (
            tx.connection.execute(
                text("SELECT * FROM asset_organization_events WHERE event_id=:i"), {"i": identity}
            )
            .mappings()
            .first()
        )
        require(row is not None, "ORGANIZATION_BATCH_CORRUPT")
        return read_event(row)

    def usage(self, tx, selection):
        row = (
            tx.connection.execute(
                text("SELECT * FROM asset_selection_usage WHERE selection_id=:s"), {"s": selection}
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    def create(self, tx, identity, selection, command):
        stamp = now()
        digest = checksum(command)
        tx.connection.execute(
            text(
                "INSERT INTO organization_batches(batch_id,selection_id,command_json,command_checksum,created_at) VALUES(:b,:s,:c,:h,:t)"
            ),
            {"b": identity, "s": selection["selection_id"], "c": canonical(command), "h": digest, "t": stamp},
        )
        self.claim(
            tx,
            "assets.organization",
            identity,
            digest,
            selection["selection_id"],
            selection["snapshot_checksum"],
            selection["revision"],
        )

    def attempt(self, tx, data, job_id, ordinal, retry_of):
        validate_attempt(data)
        tx.connection.execute(
            text(
                "INSERT INTO organization_attempts(attempt_id,batch_id,ordinal,mode,job_id,created_at,retry_of_attempt_id,data_json,checksum) VALUES(:i,:b,:o,:m,:j,:t,:p,:d,:h)"
            ),
            {
                "i": data["attempt_id"],
                "b": data["batch_id"],
                "o": ordinal,
                "m": data["mode"],
                "j": job_id,
                "t": now(),
                "p": retry_of,
                "d": canonical(data),
                "h": checksum(data),
            },
        )

    def item(self, tx, data):
        validate_item(data)
        tx.connection.execute(
            text(
                "INSERT INTO organization_batch_items(attempt_id,asset_id,batch_id,mode,outcome,event_id,data_json,checksum) VALUES(:attempt_id,:asset_id,:batch_id,:mode,:outcome,:event_id,:d,:h)"
            ),
            data | {"d": canonical(data), "h": checksum(data)},
        )

    def bump(self, tx, identity, undo=False):
        tx.connection.execute(
            text(
                "UPDATE organization_batches SET revision=revision+1,undo_started=CASE WHEN :u THEN 1 ELSE undo_started END WHERE batch_id=:b"
            ),
            {"b": identity, "u": undo},
        )

    def latest_attempt_id(self, tx, identity):
        return tx.connection.execute(
            text(
                "SELECT attempt_id FROM organization_attempts WHERE batch_id=:i ORDER BY ordinal DESC LIMIT 1"
            ),
            {"i": identity},
        ).scalar_one()

    def listing(self, tx):
        return (
            tx.connection.execute(
                text("SELECT batch_id FROM organization_batches ORDER BY created_at DESC,batch_id DESC")
            )
            .scalars()
            .all()
        )
