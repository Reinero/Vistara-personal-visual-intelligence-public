from sqlalchemy import text

from pvi_core.kernel.manual_members import read_attempt, read_batch, read_result
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import now


class ManualMemberRecords:
    def batch(self, tx, identity):
        row = (
            tx.connection.execute(
                text("SELECT * FROM manual_member_batches WHERE batch_id=:i"), {"i": identity}
            )
            .mappings()
            .first()
        )
        require(row is not None, "BATCH_NOT_FOUND", status=404)
        return read_batch(row)

    def create(self, tx, identity, command):
        tx.connection.execute(
            text(
                "INSERT INTO manual_member_batches(batch_id,album_id,selection_id,command_json,command_checksum,created_at) VALUES(:b,:a,:s,:d,:h,:t)"
            ),
            {
                "b": identity,
                "a": command["album_id"],
                "s": command["selection_id"],
                "d": canonical(command),
                "h": checksum(command),
                "t": now(),
            },
        )

    def attempts(self, tx, identity):
        return [
            read_attempt(r)
            for r in tx.connection.execute(
                text("SELECT * FROM manual_member_attempts WHERE batch_id=:i ORDER BY sequence"),
                {"i": identity},
            ).mappings()
        ]

    def results(self, tx, identity):
        return [
            read_result(r)
            for r in tx.connection.execute(
                text(
                    "SELECT r.* FROM manual_member_results r LEFT JOIN manual_member_attempts a USING(attempt_id) WHERE r.batch_id=:i OR a.batch_id=:i ORDER BY a.sequence,r.asset_id"
                ),
                {"i": identity},
            ).mappings()
        ]

    def attempt(self, tx, data, job_id, sequence, retry_of):
        row = {
            "attempt_id": data["attempt_id"],
            "batch_id": data["batch_id"],
            "sequence": sequence,
            "retry_of_attempt_id": retry_of,
            "job_id": job_id,
            "targets_json": canonical(data),
            "checksum": checksum(data),
            "created_at": now(),
        }
        read_attempt(row)
        tx.connection.execute(
            text(
                "INSERT INTO manual_member_attempts(attempt_id,batch_id,sequence,retry_of_attempt_id,job_id,targets_json,checksum,created_at) VALUES(:attempt_id,:batch_id,:sequence,:retry_of_attempt_id,:job_id,:targets_json,:checksum,:created_at)"
            ),
            row,
        )

    def result(self, tx, data):
        row = data | {"data_json": canonical(data), "checksum": checksum(data)}
        read_result(row)
        tx.connection.execute(
            text(
                "INSERT INTO manual_member_results(attempt_id,asset_id,batch_id,outcome,reason_code,event_id,data_json,checksum) VALUES(:attempt_id,:asset_id,:batch_id,:outcome,:reason_code,:event_id,:data_json,:checksum)"
            ),
            row,
        )

    def bump(self, tx, identity):
        tx.connection.execute(
            text("UPDATE manual_member_batches SET revision=revision+1 WHERE batch_id=:i"), {"i": identity}
        )

    def latest_attempt_id(self, tx, identity):
        return tx.connection.execute(
            text(
                "SELECT attempt_id FROM manual_member_attempts WHERE batch_id=:i ORDER BY sequence DESC LIMIT 1"
            ),
            {"i": identity},
        ).scalar_one()

    def listing(self, tx):
        return (
            tx.connection.execute(
                text("SELECT batch_id FROM manual_member_batches ORDER BY created_at DESC,batch_id DESC")
            )
            .scalars()
            .all()
        )

    def active(self, tx):
        return [
            dict(r)
            for r in tx.connection.execute(
                text(
                    "SELECT a.batch_id,a.job_id,j.state,j.cancel_requested FROM manual_member_attempts a JOIN jobs j USING(job_id) WHERE j.state IN ('QUEUED','RUNNING')"
                )
            ).mappings()
        ]
