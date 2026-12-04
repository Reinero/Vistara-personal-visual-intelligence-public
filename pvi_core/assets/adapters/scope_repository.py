import json
import time

from sqlalchemy import text

from pvi_core.kernel.ingest_handoff import validate_handoff_status, validate_source_context
from pvi_core.kernel.ingest_results import validate_decode_limits
from pvi_core.kernel.tag_types import canonical, require
from pvi_core.kernel.types import PVIError, now, uid


class ScopeRecords:
    def intent(self, tx, identity=None, batch_id=None):
        from pvi_core.kernel.tag_types import checked

        row = (
            tx.connection.execute(
                text(
                    "SELECT * FROM ingest_tag_intents WHERE (:i IS NULL OR intent_id=:i) AND (:b IS NULL OR batch_id=:b) ORDER BY sequence DESC LIMIT 1"
                ),
                {"i": identity, "b": batch_id},
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        if row["current_handoff_id"]:
            owner = tx.connection.execute(
                text("SELECT intent_id FROM ingest_handoffs WHERE handoff_id=:h"),
                {"h": row["current_handoff_id"]},
            ).scalar()
            require(owner == row["intent_id"], "HANDOFF_CORRUPT")
        return dict(row) | {"context": validate_source_context(checked(row["context_json"], row["checksum"]))}

    def create_intent(self, tx, batch_id, context, origin):
        from pvi_core.kernel.tag_types import checksum

        identity = uid()
        seq = tx.connection.execute(
            text("SELECT COALESCE(MAX(sequence),0)+1 FROM ingest_tag_intents WHERE batch_id=:b"),
            {"b": batch_id},
        ).scalar()
        tx.connection.execute(
            text(
                "INSERT INTO ingest_tag_intents(intent_id,batch_id,sequence,origin,context_json,checksum,state,created_at) VALUES(:i,:b,:s,:o,:c,:h,'WAITING_INGEST',:t)"
            ),
            {
                "i": identity,
                "b": batch_id,
                "s": seq,
                "o": origin,
                "c": canonical(context),
                "h": checksum(context),
                "t": now(),
            },
        )
        return self.intent(tx, identity)

    def update_intent(self, tx, identity, **fields):
        assert set(fields) <= {"state", "cancel_requested", "current_handoff_id"}
        tx.connection.execute(
            text(
                "UPDATE ingest_tag_intents SET "
                + ",".join(k + "=:" + k for k in fields)
                + " WHERE intent_id=:identity"
            ),
            {**fields, "identity": identity},
        )

    def handoff(self, tx, identity):
        from pvi_core.kernel.tag_types import checked

        row = (
            tx.connection.execute(text("SELECT * FROM ingest_handoffs WHERE handoff_id=:i"), {"i": identity})
            .mappings()
            .first()
        )
        require(row is not None, "HANDOFF_NOT_FOUND", status=404)
        validate_handoff_status(row)
        pool = checked(row["pool_json"], row["checksum"])
        parent = (
            tx.connection.execute(
                text("SELECT batch_id,checksum FROM ingest_tag_intents WHERE intent_id=:i"),
                {"i": row["intent_id"]},
            )
            .mappings()
            .first()
        )
        require(
            parent
            and pool.get("batch_id") == parent["batch_id"]
            and pool.get("context_checksum") == parent["checksum"]
            and pool.get("result_id") == row["result_id"],
            "HANDOFF_CORRUPT",
        )
        for field, table, key in (
            ("group_id", "ingest_handoff_groups", "group_id"),
            ("publication_job_id", "ingest_handoff_publications", "job_id"),
        ):
            if row[field]:
                owner = tx.connection.execute(
                    text(f"SELECT handoff_id FROM {table} WHERE {key}=:k"), {"k": row[field]}
                ).scalar()
                require(owner == identity, "HANDOFF_CORRUPT")
        return dict(row) | {"pool": pool}

    def handoffs(self, tx, active_only=False):
        where = " WHERE state IN ('WAITING','QUEUED','RUNNING','PUBLISHING')" if active_only else ""
        return list(
            tx.connection.execute(
                text("SELECT handoff_id FROM ingest_handoffs" + where + " ORDER BY created_at,handoff_id")
            ).scalars()
        )

    def add_handoff(self, tx, intent_id, result_id, pool):
        from pvi_core.kernel.tag_types import checksum

        old = tx.connection.execute(
            text("SELECT handoff_id FROM ingest_handoffs WHERE intent_id=:i AND result_id=:r"),
            {"i": intent_id, "r": result_id},
        ).scalar()
        if old:
            return self.handoff(tx, old)
        identity = uid()
        tx.connection.execute(
            text(
                "INSERT INTO ingest_handoffs(handoff_id,intent_id,result_id,pool_json,checksum,state,created_at) VALUES(:h,:i,:r,:p,:c,'WAITING',:t)"
            ),
            {
                "h": identity,
                "i": intent_id,
                "r": result_id,
                "p": canonical(pool),
                "c": checksum(pool),
                "t": now(),
            },
        )
        self.update_intent(tx, intent_id, current_handoff_id=identity, state="WAITING")
        return self.handoff(tx, identity)

    def update_handoff(self, tx, identity, **fields):
        assert set(fields) <= {
            "state",
            "error_code",
            "group_id",
            "publication_job_id",
            "target_watermark",
            "publication_state",
        }
        tx.connection.execute(
            text(
                "UPDATE ingest_handoffs SET "
                + ",".join(k + "=:" + k for k in fields)
                + " WHERE handoff_id=:identity"
            ),
            {**fields, "identity": identity},
        )

    def link_handoff(self, tx, identity, group_id=None, job_id=None):
        if group_id:
            tx.connection.execute(
                text("INSERT INTO ingest_handoff_groups VALUES(:g,:h,:t)"),
                {"g": group_id, "h": identity, "t": now()},
            )
            self.update_handoff(tx, identity, group_id=group_id)
        if job_id:
            tx.connection.execute(
                text("INSERT INTO ingest_handoff_publications VALUES(:j,:h,:t)"),
                {"j": job_id, "h": identity, "t": now()},
            )
            self.update_handoff(tx, identity, publication_job_id=job_id)

    def handoff_for_publication(self, tx, job_id):
        return tx.connection.execute(
            text("SELECT handoff_id FROM ingest_handoff_publications WHERE job_id=:j"), {"j": job_id}
        ).scalar()

    def active_tag_intent(self, tx):
        return tx.connection.execute(
            text(
                "SELECT batch_id FROM ingest_tag_intents WHERE state IN ('WAITING_INGEST','WAITING','QUEUED','RUNNING','PUBLISHING') LIMIT 1"
            )
        ).scalar()

    def pending_batches(self, tx):
        return list(
            tx.connection.execute(
                text("""SELECT b.batch_id FROM ingest_batches b
            LEFT JOIN ingest_attempts a ON a.attempt_id=b.current_attempt_id LEFT JOIN jobs j USING(job_id)
            WHERE b.state IN ('QUEUED','RUNNING') AND
            (j.state IN ('SUCCEEDED','PARTIAL','FAILED','CANCELLED') OR a.attempt_id IS NULL OR j.job_id IS NULL)
            ORDER BY b.created_at,b.batch_id""")
            ).scalars()
        )

    def batch(self, tx, identity):
        row = (
            tx.connection.execute(text("SELECT * FROM ingest_batches WHERE batch_id=:i"), {"i": identity})
            .mappings()
            .first()
        )
        require(row is not None, "BATCH_NOT_FOUND", status=404)
        return dict(row)

    def attempt(self, tx, identity):
        row = (
            tx.connection.execute(text("SELECT * FROM ingest_attempts WHERE attempt_id=:i"), {"i": identity})
            .mappings()
            .first()
        )
        require(row is not None, "EXECUTION_RECORD_MISSING")
        result = dict(row)
        try:
            result["decode_limits"] = validate_decode_limits(json.loads(result.pop("decode_limits_json")))
        except (ValueError, TypeError) as exc:
            raise PVIError("EXECUTION_RECORD_INVALID", "范围导入的冻结解码配置损坏", 409) from exc
        return result

    def active_batch(self, tx):
        return tx.connection.execute(
            text("""SELECT b.batch_id FROM ingest_batches b
          LEFT JOIN ingest_attempts a ON a.attempt_id=b.current_attempt_id LEFT JOIN jobs j USING(job_id)
          WHERE j.state IN ('QUEUED','RUNNING') OR b.state IN ('QUEUED','RUNNING') OR b.error_code='AUTO_PROCESS_CONFLICT' LIMIT 1""")
        ).scalar()

    def create_attempt(self, tx, batch_id, job_id, library_revision, limits, previous=None):
        identity = uid()
        tx.connection.execute(
            text("""INSERT INTO ingest_attempts VALUES(:i,:b,:j,:p,:r,:l,:t)"""),
            {
                "i": identity,
                "b": batch_id,
                "j": job_id,
                "p": previous,
                "r": library_revision,
                "l": canonical(limits),
                "t": now(),
            },
        )
        tx.connection.execute(
            text("""UPDATE ingest_batches SET current_attempt_id=:a,state='QUEUED',
          error_code=NULL,revision=revision+:bump WHERE batch_id=:b"""),
            {"a": identity, "b": batch_id, "bump": int(previous is not None)},
        )
        return identity

    def item(self, tx, batch_id, item_id):
        row = (
            tx.connection.execute(
                text("SELECT * FROM ingest_items WHERE batch_id=:b AND item_id=:i"),
                {"b": batch_id, "i": item_id},
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    def items(self, tx, batch_id):
        return [
            dict(r)
            for r in tx.connection.execute(
                text("SELECT * FROM ingest_items WHERE batch_id=:b ORDER BY item_id"), {"b": batch_id}
            ).mappings()
        ]

    def record_item(
        self,
        tx,
        batch_id,
        attempt_id,
        item_id,
        state,
        asset_id=None,
        sha256=None,
        file_id=None,
        error_code=None,
    ):
        args = dict(
            b=batch_id, a=attempt_id, i=item_id, s=state, asset=asset_id, h=sha256, f=file_id, e=error_code
        )
        tx.connection.execute(
            text("""INSERT INTO ingest_item_history VALUES(:a,:i,:s,:asset,:h,:f,:e)"""), args
        )
        tx.connection.execute(
            text("""INSERT INTO ingest_items VALUES(:b,:i,:a,:s,:asset,:h,:f,:e)
          ON CONFLICT(batch_id,item_id) DO UPDATE SET attempt_id=:a,state=:s,asset_id=:asset,sha256=:h,file_id=:f,error_code=:e"""),
            args,
        )

    def counts(self, tx, batch_id):
        rows = tx.connection.execute(
            text("SELECT state,count(*) AS n FROM ingest_items WHERE batch_id=:b GROUP BY state"),
            {"b": batch_id},
        ).mappings()
        result = {"succeeded": 0, "failed": 0}
        for row in rows:
            result[row["state"].lower()] = row["n"]
        result["unique_assets"] = tx.connection.execute(
            text("SELECT count(DISTINCT asset_id) FROM ingest_items WHERE batch_id=:b AND state='SUCCEEDED'"),
            {"b": batch_id},
        ).scalar()
        return result

    def control(self, tx, batch_id):
        tx.connection.execute(
            text("UPDATE ingest_batches SET revision=revision+1 WHERE batch_id=:b"), {"b": batch_id}
        )

    def finish(self, tx, batch_id, attempt_id, state, error_code, data):
        from pvi_core.kernel.tag_types import checksum

        digest = checksum(data)
        tx.connection.execute(
            text("INSERT INTO ingest_results VALUES(:i,:b,:a,:d,:h,:t)"),
            {"i": digest, "b": batch_id, "a": attempt_id, "d": canonical(data), "h": digest, "t": now()},
        )
        tx.connection.execute(
            text(
                "UPDATE ingest_batches SET state=:s,error_code=:e,result_id=:r,revision=revision+1 WHERE batch_id=:b"
            ),
            {"b": batch_id, "s": state, "e": error_code, "r": digest},
        )
        return digest

    def result(self, tx, identity):
        from pvi_core.kernel.tag_types import checked

        row = (
            tx.connection.execute(text("SELECT * FROM ingest_results WHERE result_id=:i"), {"i": identity})
            .mappings()
            .first()
        )
        require(row is not None, "RESULT_MANIFEST_CORRUPT")
        try:
            data = checked(row["data_json"], row["checksum"])
            require(
                row["result_id"] == row["checksum"]
                and data.get("format_version") == 1
                and data.get("batch_id") == row["batch_id"]
                and data.get("attempt_id") == row["attempt_id"]
                and data.get("input_hash") == self.batch(tx, row["batch_id"])["input_manifest_hash"],
                "RESULT_MANIFEST_CORRUPT",
            )
            return data
        except (ValueError, TypeError, KeyError, PVIError) as exc:
            raise PVIError("RESULT_MANIFEST_CORRUPT", "导入结果快照损坏，请恢复有效备份", 409) from exc

    def batch_list(self, tx, library_id=None, state=None):
        return [
            dict(row)
            for row in tx.connection.execute(
                text("""SELECT b.* FROM ingest_batches b
          JOIN ingest_preparations p USING(preparation_id) WHERE (:l IS NULL OR p.library_id=:l)
          AND (:s IS NULL OR b.state=:s) ORDER BY b.created_at DESC,b.batch_id DESC"""),
                {"l": library_id, "s": state},
            ).mappings()
        ]

    def get(self, tx, identity):
        row = (
            tx.connection.execute(
                text("SELECT * FROM ingest_preparations WHERE preparation_id=:i"), {"i": identity}
            )
            .mappings()
            .first()
        )
        require(row is not None, "PREPARATION_NOT_FOUND", status=404)
        result = dict(row)
        for field in ("selection", "limits"):
            result[field] = json.loads(result.pop(field + "_json"))
        result["root_identity"] = json.loads(result["root_identity"])
        return result

    def create(self, tx, identity, library, root_id, selection, limits, job_id):
        tx.connection.execute(
            text("""INSERT INTO ingest_preparations(
          preparation_id,library_id,library_revision,root_identity,selection_json,limits_json,job_id,created_at)
          VALUES(:i,:l,:r,:root,:s,:lim,:j,:t)"""),
            {
                "i": identity,
                "l": library["library_id"],
                "r": library["revision"],
                "root": canonical(root_id),
                "s": canonical(selection),
                "lim": canonical(limits),
                "j": job_id,
                "t": now(),
            },
        )

    def bump(self, tx, identity):
        tx.connection.execute(
            text("UPDATE ingest_preparations SET revision=revision+1 WHERE preparation_id=:i"),
            {"i": identity},
        )

    def ready(self, tx, identity, ref, digest):
        stamp = time.time()
        tx.connection.execute(
            text("""UPDATE ingest_preparations SET manifest_ref=:ref,manifest_hash=:h,
          ready_at=:t,expires_at=:exp,revision=revision+1 WHERE preparation_id=:i AND manifest_ref IS NULL"""),
            {"i": identity, "ref": ref, "h": digest, "t": stamp, "exp": stamp + 3600},
        )

    def accept(self, tx, row):
        identity = uid()
        tx.connection.execute(
            text("""INSERT INTO ingest_batches(batch_id,preparation_id,input_manifest_ref,
          input_manifest_hash,mode,created_at) VALUES(:i,:p,:ref,:h,'IMPORT_ONLY',:t)"""),
            {
                "i": identity,
                "p": row["preparation_id"],
                "ref": row["manifest_ref"],
                "h": row["manifest_hash"],
                "t": now(),
            },
        )
        tx.connection.execute(
            text("""UPDATE ingest_preparations SET accepted_batch_id=:b,revision=revision+1
          WHERE preparation_id=:i"""),
            {"b": identity, "i": row["preparation_id"]},
        )
        return identity
