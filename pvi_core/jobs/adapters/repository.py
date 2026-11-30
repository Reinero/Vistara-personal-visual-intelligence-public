import base64
import json
import time
from datetime import datetime, timedelta

from sqlalchemy import bindparam, text

from pvi_core.kernel.rendition_jobs import VERSION as SINGLE_RENDITION_VERSION
from pvi_core.kernel.types import PVIError, now, uid

TERMINAL = {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}


class SQLJobs:
    def scan_requests(self, tx):
        ids = tx.connection.execute(text("""
            WITH attempts AS (
                SELECT j.job_id, j.state, j.created_at, p.accepted_batch_id,
                       row_number() OVER (
                           PARTITION BY p.library_id, p.selection_json,
                                        json_extract(j.payload_json, '$.tag_context.review_sources'),
                                        json_extract(j.payload_json, '$.tag_context.members')
                           ORDER BY j.created_at DESC, j.rowid DESC
                       ) AS latest
                FROM jobs j JOIN ingest_preparations p ON p.job_id=j.job_id
                WHERE j.kind='assets.scope_prepare'
                  AND CASE WHEN json_valid(j.payload_json) THEN json_type(j.payload_json,'$.tag_context') END='object'
            )
            SELECT job_id FROM attempts
            WHERE accepted_batch_id IS NULL AND (latest=1 OR state IN ('RUNNING','QUEUED'))
            ORDER BY CASE WHEN state IN ('RUNNING','QUEUED') THEN 0 ELSE 1 END, created_at DESC
            LIMIT 50
        """)).scalars()
        return [self.get(tx, identity) for identity in ids]

    def active_jobs(self, tx):
        return [
            dict(row)
            for row in tx.connection.execute(
                text(
                    "SELECT job_id,kind,state FROM jobs WHERE state IN ('QUEUED','RUNNING') ORDER BY created_at,job_id LIMIT 50"
                )
            ).mappings()
        ]

    def on_people_import(self, tx, batch_id, items):
        if tx.connection.execute(text("SELECT 1 FROM people_imports WHERE batch_id=:b"), {"b": batch_id}).scalar():
            assets = sorted({r["asset_id"] for r in items if r["state"] == "SUCCEEDED" and r["asset_id"]})
            if assets:
                self.submit_people(tx, {"assets": assets, "batch": batch_id})

    def submit_collection_followup(self, tx, payload):
        from pvi_core.workflows.collection_automation import FOLLOWUP

        return self._submit_kind(tx, FOLLOWUP, payload)

    def submit_people(self, tx, payload):
        return self._submit_kind(tx, "people.scan", payload)

    def scan_option(self, tx, name, batch):
        return bool(tx.connection.execute(text("SELECT 1 FROM app_state WHERE name=:k"),
                                         {"k":"tag-scan-"+name+":"+batch}).scalar())

    def publish_when_scanned(self, tx, batch):
        tx.connection.execute(text("INSERT OR REPLACE INTO app_state(name,value) VALUES(:k,'1')"),
                              {"k":"tag-scan-publish:"+batch})

    def scan_held(self, tx, batch):
        return bool(tx.connection.execute(text("SELECT 1 FROM app_state WHERE name LIKE 'tag-scan-held:%' AND value=:b LIMIT 1"),
                                          {"b":batch}).scalar())

    def scan_paused(self, tx, batch):
        return bool(tx.connection.execute(text("SELECT 1 FROM app_state WHERE name=:k"),
                                          {"k": "tag-scan-pause:"+batch}).scalar())

    def set_scan_paused(self, tx, batch, paused):
        if paused:
            tx.connection.execute(text("INSERT OR REPLACE INTO app_state(name,value) VALUES(:k,'1')"),
                                  {"k": "tag-scan-pause:"+batch})
        else:
            tx.connection.execute(text("DELETE FROM app_state WHERE name=:k OR (name LIKE 'tag-scan-held:%' AND value=:b)"),
                                  {"k": "tag-scan-pause:"+batch, "b":batch})

    def defer_scan(self, tx, job, handoff):
        batch = tx.connection.execute(text("""SELECT i.batch_id FROM ingest_handoffs h
            JOIN ingest_tag_intents i USING(intent_id) JOIN app_state s ON s.name='tag-scan-pause:'||i.batch_id
            WHERE h.handoff_id=:h"""), {"h":handoff}).scalar()
        if not batch:
            return False
        self.guard(tx,job["job_id"],job["lease_token"])
        tx.connection.execute(text("INSERT OR REPLACE INTO app_state(name,value) VALUES(:k,:b)"),
                              {"k":"tag-scan-held:"+job["job_id"],"b":batch})
        tx.connection.execute(text("""UPDATE jobs SET state='QUEUED',lease_token=NULL,lease_until=NULL,
            attempts=attempts-1 WHERE job_id=:j"""), {"j":job["job_id"]})
        return True

    def submit_rendition(self, tx, payload, retry_of=None):
        return self._submit_kind(tx, "assets.rendition_prepare", payload, retry_of)

    def active_kind(self, tx, kind):
        rows = tx.connection.execute(
            text("SELECT job_id FROM jobs WHERE kind=:kind AND state IN ('QUEUED','RUNNING')"), {"kind": kind}
        ).scalars()
        return [self.get(tx, identity) for identity in rows]

    def submit_manual_members(self, tx, batch_id, attempt_id):
        return self._submit_kind(
            tx, "collections.manual_members", {"batch_id": batch_id, "attempt_id": attempt_id}
        )

    def submit_member_selection(self, tx, selection_id):
        return self._submit_kind(tx, "assets.member_selection_prepare", {"selection_id": selection_id})

    def cancel_manual_disabled(self, tx, job_id):
        job = self.get(tx, job_id)
        if job["kind"] not in {"collections.manual_members", "assets.member_selection_prepare"}:
            raise PVIError("MEMBER_BATCH_CORRUPT", "错误任务归属", 409)
        if job["state"] not in TERMINAL:
            tx.connection.execute(
                text(
                    "UPDATE jobs SET cancel_requested=1,state=CASE WHEN state='QUEUED' THEN 'CANCELLED' ELSE state END,error_json=:e,updated_at=:t WHERE job_id=:j"
                ),
                {
                    "j": job_id,
                    "e": json.dumps({"code": "MODULE_DISABLED", "message": "相册模块已停用，已提交成员保留"}),
                    "t": now(),
                },
            )
        return self.get(tx, job_id)

    def submit_organization(self, tx, batch_id, attempt_id):
        return self._submit_kind(
            tx, "assets.organization_batch", {"batch_id": batch_id, "attempt_id": attempt_id}
        )

    def submit_selection(self, tx, selection_id):
        return self._submit_kind(tx, "assets.selection_prepare", {"selection_id": selection_id})

    def submit_scope_execution(self, tx, library_id, payload, retry_of=None):
        if self.busy(tx, library_id):
            raise PVIError("LIBRARY_BUSY", "A library task is already queued or running", 409)
        job = self._submit_kind(tx, "workflows.scoped_ingest", payload, retry_of)
        tx.connection.execute(
            text("UPDATE jobs SET library_id=:l WHERE job_id=:j"), {"l": library_id, "j": job["job_id"]}
        )
        return self.get(tx, job["job_id"])

    def submit_scope(self, tx, library_id, payload):
        if self.busy(tx, library_id):
            raise PVIError("LIBRARY_BUSY", "A library task is already queued or running", 409)
        job = self._submit_kind(tx, "assets.scope_prepare", payload)
        tx.connection.execute(
            text("UPDATE jobs SET library_id=:l WHERE job_id=:j"), {"l": library_id, "j": job["job_id"]}
        )
        return self.get(tx, job["job_id"])

    def cancel_prepared_scope(self, tx, job_id):
        job = self.get(tx, job_id)
        if job["kind"] != "assets.scope_prepare" or job["state"] != "SUCCEEDED":
            raise PVIError("REVISION_CONFLICT", "Preparation changed", 409)
        tx.connection.execute(
            # Preparation withdrawal invalidates the ready selection, not completed IO.
            text("UPDATE jobs SET cancel_requested=1,updated_at=:t WHERE job_id=:i"),
            {"i": job_id, "t": now()},
        )

    def submit_evaluation(self, tx, kind, payload, retry_of=None):
        assert kind in {
            "workflows.retrieval.sealed",
            "evaluation.annotation.candidates",
            "workflows.annotation.rank",
            "evaluation.annotation.report",
        }
        return self._submit_kind(tx, kind, payload, retry_of)

    def submit_tagging(self, tx, kind, payload, retry_of=None):
        assert kind in {
            "workflows.tags.predict",
            "workflows.tags.legacy_import",
            "workflows.tags.project",
            "workflows.tags.source_set_build",
        }
        return self._submit_kind(tx, kind, payload, retry_of)

    def _submit_kind(self, tx, kind, payload, retry_of=None):
        encoded = json.dumps({"payload_version": 1, **payload}, sort_keys=True)
        existing = tx.connection.execute(
            text(
                "SELECT job_id FROM jobs WHERE kind=:k AND payload_json=:p AND state IN ('QUEUED','RUNNING') LIMIT 1"
            ),
            {"k": kind, "p": encoded},
        ).scalar()
        if existing:
            return self.get(tx, existing)
        identity = uid()
        tx.connection.execute(
            text(
                "INSERT INTO jobs(job_id,kind,payload_json,state,created_at,updated_at,retry_of) VALUES(:i,:k,:p,'QUEUED',:t,:t,:r)"
            ),
            {
                "i": identity,
                "k": kind,
                "p": encoded,
                "t": now(),
                "r": retry_of,
            },
        )
        return self.get(tx, identity)

    def submit_annotation(self, tx, project_id):
        identity = uid()
        tx.connection.execute(
            text(
                "INSERT INTO jobs(job_id,kind,payload_json,state,created_at,updated_at) VALUES(:i,'evaluation.annotation.prepare',:p,'QUEUED',:t,:t)"
            ),
            {"i": identity, "p": json.dumps({"payload_version": 1, "project_id": project_id}), "t": now()},
        )
        return self.get(tx, identity)

    def __init__(self, store, lease_seconds=60, max_attempts=4, *, interactive_aging_seconds=120):
        self.store, self.lease_seconds, self.max_attempts = store, lease_seconds, max_attempts
        self.interactive_aging_seconds = interactive_aging_seconds

    def busy(self, tx, library_id):
        return tx.connection.execute(
            text("SELECT job_id FROM jobs WHERE library_id=:id AND state IN ('QUEUED','RUNNING') LIMIT 1"),
            {"id": library_id},
        ).scalar()

    def submit(self, tx, library_id, payload, retry_of=None):
        existing = self.busy(tx, library_id)
        if existing:
            current = self.get(tx, existing)
            if current["kind"] != "workflows.library_ingest":
                raise PVIError("LIBRARY_BUSY", "Scope preparation owns this library", 409)
            return current
        identity, stamp = uid(), now()
        tx.connection.execute(
            text("""INSERT INTO jobs(job_id,kind,payload_json,state,created_at,updated_at,library_id,retry_of)
            VALUES(:id,'workflows.library_ingest',:p,'QUEUED',:t,:t,:lib,:retry)"""),
            {"id": identity, "p": json.dumps(payload), "t": stamp, "lib": library_id, "retry": retry_of},
        )
        return self.get(tx, identity)

    def submit_index(self, tx, payload):
        existing = tx.connection.execute(
            text(
                "SELECT job_id FROM jobs WHERE kind='workflows.rebuild_visual' AND state IN ('QUEUED','RUNNING') LIMIT 1"
            )
        ).scalar()
        if existing:
            return self.get(tx, existing)
        identity, stamp = uid(), now()
        tx.connection.execute(
            text(
                "INSERT INTO jobs(job_id,kind,payload_json,state,created_at,updated_at) VALUES(:i,'workflows.rebuild_visual',:p,'QUEUED',:t,:t)"
            ),
            {"i": identity, "p": json.dumps(payload), "t": stamp},
        )
        return self.get(tx, identity)

    def get(self, tx, job_id):
        row = (
            tx.connection.execute(text("SELECT * FROM jobs WHERE job_id=:id"), {"id": job_id})
            .mappings()
            .first()
        )
        if not row:
            raise PVIError("JOB_NOT_FOUND", "Task not found", 404)
        d = dict(row)
        try:
            d["payload"] = json.loads(d.pop("payload_json"))
            d["checkpoint"] = json.loads(d.pop("checkpoint_json"))
            d["error"] = json.loads(d.pop("error_json")) if d["error_json"] else None
            if d["kind"] in {
                "assets.selection_prepare",
                "assets.organization_batch",
                "assets.member_selection_prepare",
                "collections.manual_members",
            } and (
                not isinstance(d["payload"], dict)
                or not isinstance(d["checkpoint"], dict)
                or (d["error"] is not None and not isinstance(d["error"], dict))
            ):
                raise ValueError("invalid selection job records")
        except (ValueError, TypeError) as exc:
            if d["kind"] in {
                "assets.selection_prepare",
                "assets.organization_batch",
                "assets.member_selection_prepare",
                "collections.manual_members",
            }:
                raise PVIError("SELECTION_CORRUPT", "固定选择任务记录损坏，请恢复有效备份", 409) from exc
            raise
        d["index_updated"] = False
        d["stage"] = "SCAN"
        d["stages"] = [
            {"name": "SCAN", "state": d["state"]},
            {"name": "ENCODE", "state": "NOT_PLANNED", "reason": "ENCODER_NOT_READY"},
            {"name": "INDEX", "state": "NOT_PLANNED", "reason": "ENCODER_NOT_READY"},
        ]
        if d["kind"] == "workflows.scoped_ingest":
            d["stage"] = "SCAN"
            d["stages"] = [{"name": "SCAN", "state": d["state"]}]
        if d["kind"] == "assets.scope_prepare":
            d["stage"] = "SCOPE_PREPARE"
            d["stages"] = [{"name": "SCOPE_PREPARE", "state": d["state"]}]
        if d["kind"] == "assets.rendition_prepare":
            d["stage"] = "RENDITION"
            d["stages"] = [{"name": "RENDITION", "state": d["state"]}]
        if d["kind"] in {
            "assets.selection_prepare",
            "assets.organization_batch",
            "assets.member_selection_prepare",
            "collections.manual_members",
        }:
            d["stage"] = "FREEZE"
            d["stages"] = [{"name": "FREEZE", "state": d["state"]}]
        if d["kind"] == "assets.organization_batch":
            d["stage"] = d["checkpoint"].get("stage", "ORGANIZE")
            d["stages"] = [{"name": d["stage"], "state": d["state"]}]
        if d["kind"] == "collections.manual_members":
            d["stage"] = d["checkpoint"].get("stage", "MEMBERS")
            d["stages"] = [{"name": d["stage"], "state": d["state"]}]
        visual = d["kind"] == "workflows.rebuild_visual" or d["payload"].get("plan_visual", False)
        if d["kind"] == "evaluation.annotation.prepare":
            d["stage"] = "PREPARE"
            d["stages"] = [{"name": "PREPARE", "state": d["state"]}]
        if d["kind"] in {
            "workflows.retrieval.sealed",
            "evaluation.annotation.candidates",
            "workflows.annotation.rank",
            "evaluation.annotation.report",
        }:
            d["stage"] = {
                "workflows.retrieval.sealed": "SEALED_EVALUATION",
                "evaluation.annotation.candidates": "CLUSTERS",
                "workflows.annotation.rank": "RANK",
                "evaluation.annotation.report": "REPORT",
            }[d["kind"]]
            d["stages"] = [{"name": d["stage"], "state": d["state"]}]
        if d["kind"] in {"workflows.tags.predict", "workflows.tags.legacy_import"}:
            d["stage"] = d["checkpoint"].get("stage", "VERIFY")
            stages = ["VERIFY", "PREDICT" if d["kind"] == "workflows.tags.predict" else "IMPORT", "PUBLISH"]
            current = stages.index(d["stage"]) if d["stage"] in stages else 0
            d["stages"] = [
                {"name": s, "state": "SUCCEEDED" if i < current else d["state"] if i == current else "QUEUED"}
                for i, s in enumerate(stages)
            ]
            if current == 2:
                failed = d["checkpoint"].get("failed", 0)
                succeeded = d["checkpoint"].get("succeeded", 0)
                d["stages"][1]["state"] = (
                    "PARTIAL" if failed and succeeded else "FAILED" if failed else "SUCCEEDED"
                )
                if d["state"] in {"SUCCEEDED", "PARTIAL", "FAILED"}:
                    d["stages"][2]["state"] = "SUCCEEDED"
        if d["kind"] in {"workflows.tags.project", "workflows.tags.source_set_build"}:
            d["stage"] = "PROJECTION"
            d["stages"] = [{"name": "PROJECTION", "state": d["state"]}]
        if visual:
            d["stage"] = d["checkpoint"].get("stage", "SCAN" if d["library_id"] else "ENCODE")
            d["stages"] = [
                {
                    "name": "SCAN",
                    "state": "NOT_PLANNED"
                    if not d["library_id"]
                    else "SUCCEEDED"
                    if d["stage"] != "SCAN"
                    else d["state"],
                },
                {
                    "name": "ENCODE",
                    "state": "SUCCEEDED"
                    if d["stage"] == "INDEX"
                    else d["state"]
                    if d["stage"] == "ENCODE"
                    else "QUEUED",
                },
                {
                    "name": "INDEX",
                    "state": d["checkpoint"].get(
                        "index_state", d["state"] if d["stage"] == "INDEX" else "QUEUED"
                    ),
                },
            ]
        d["available_actions"] = {
            "cancel": {
                "allowed": d["state"] not in TERMINAL
                and d["kind"]
                not in {
                    "assets.selection_prepare",
                    "assets.organization_batch",
                    "assets.member_selection_prepare",
                    "collections.manual_members",
                }
            },
            "retry": {
                "allowed": d["kind"]
                not in {
                    "assets.scope_prepare",
                    "workflows.scoped_ingest",
                    "assets.selection_prepare",
                    "assets.organization_batch",
                    "assets.member_selection_prepare",
                    "collections.manual_members",
                }
                and d["state"] in {"PARTIAL", "FAILED", "CANCELLED"}
            },
        }
        return d

    def desktop_activity(self, tx):
        active = tx.connection.execute(text(
            "SELECT COUNT(*) FROM jobs WHERE state IN ('QUEUED','RUNNING')"
        )).scalar_one()
        retryable = tx.connection.execute(text("""
            SELECT j.job_id, j.state, l.display_name AS collection,
                (SELECT op.operation_id FROM collection_lifecycle op
                 WHERE op.library_id=j.library_id AND json_extract(op.result_json, '$.job_id')=j.job_id
                 ORDER BY op.rowid DESC LIMIT 1) AS operation
            FROM jobs j LEFT JOIN libraries l ON l.library_id=j.library_id
            WHERE j.kind = 'workflows.library_ingest'
                AND j.state IN ('CANCELLED','FAILED','PARTIAL')
                AND NOT EXISTS (SELECT 1 FROM jobs child WHERE child.retry_of=j.job_id)
            ORDER BY j.created_at DESC, j.job_id DESC LIMIT 20
        """)).mappings().all()
        return {"active": active, "retryable": [dict(row) for row in retryable]}

    def list(self, tx, before=None, limit=50):
        query = "SELECT job_id FROM jobs"
        args = {"limit": limit + 1}
        if before:
            try:
                position = json.loads(base64.urlsafe_b64decode(before))
                if (
                    not isinstance(position, list)
                    or len(position) != 2
                    or not all(isinstance(v, str) for v in position)
                ):
                    raise ValueError()
            except (ValueError, TypeError):
                raise PVIError("INVALID_CURSOR", "Invalid task cursor", 400) from None
            query += " WHERE (created_at,job_id) < (:time,:id)"
            args.update(time=position[0], id=position[1])
        ids = (
            tx.connection.execute(text(query + " ORDER BY created_at DESC,job_id DESC LIMIT :limit"), args)
            .scalars()
            .all()
        )
        rows = [self.get(tx, i) for i in ids]
        return {
            "items": rows[:limit],
            "next_cursor": base64.urlsafe_b64encode(
                json.dumps([rows[limit - 1]["created_at"], rows[limit - 1]["job_id"]]).encode()
            ).decode()
            if len(rows) > limit
            else None,
        }

    def items(self, tx, job_id, after="", limit=50, states=None):
        self.get(tx, job_id)
        query = "SELECT * FROM job_items WHERE job_id=:j AND item_key>:a"
        args = {"j": job_id, "a": after, "n": limit + 1}
        if states:
            query += " AND state IN :states"
            args["states"] = states
        statement = text(query + " ORDER BY item_key LIMIT :n")
        if states:
            statement = statement.bindparams(bindparam("states", expanding=True))
        rows = [dict(r) for r in tx.connection.execute(statement, args).mappings()]
        return {
            "items": rows[:limit],
            "next_cursor": rows[limit - 1]["item_key"] if len(rows) > limit else None,
        }

    def item_counts(self, tx, job_id):
        """Durable item receipts, including progress not yet checkpointed."""
        return dict(
            tx.connection.execute(
                text("SELECT state,COUNT(*) FROM job_items WHERE job_id=:id GROUP BY state"), {"id": job_id}
            ).all()
        )

    def cancel(self, tx, job_id):
        job = self.get(tx, job_id)
        if job["state"] not in TERMINAL:
            tx.connection.execute(
                text(
                    "UPDATE jobs SET cancel_requested=1,state=CASE WHEN state='QUEUED' THEN 'CANCELLED' ELSE state END,"
                    "updated_at=:t WHERE job_id=:j"
                ),
                {"j": job_id, "t": now()},
            )
        return self.get(tx, job_id)

    def claim(self, owner):
        with self.store.write() as tx:
            tx.connection.execute(
                text("""UPDATE jobs SET state=CASE WHEN cancel_requested=1 THEN 'CANCELLED'
                WHEN attempts>=:max THEN 'FAILED' ELSE 'QUEUED' END,lease_token=NULL,updated_at=:t
                WHERE state='RUNNING' AND (lease_until<:clock OR boot_epoch IS NOT :epoch)"""),
                {"max": self.max_attempts, "clock": time.time(), "t": now(), "epoch": self.store.epoch(tx)},
            )
            ready = """FROM jobs WHERE state='QUEUED' AND NOT EXISTS
                       (SELECT 1 FROM app_state WHERE name='tag-scan-held:'||jobs.job_id)"""
            order = " ORDER BY created_at,job_id LIMIT 1"
            oldest = tx.connection.execute(text("SELECT job_id,created_at " + ready + order)).first()
            if oldest is None:
                return None
            identity = oldest.job_id
            if self.interactive_aging_seconds:
                cutoff = datetime.fromisoformat(now()) - timedelta(seconds=self.interactive_aging_seconds)
                if oldest.created_at > cutoff.isoformat(timespec="microseconds"):
                    interactive = """ AND (kind='assets.member_selection_prepare' OR (
                        kind='assets.rendition_prepare'
                        AND CASE WHEN json_valid(payload_json)
                            THEN json_extract(payload_json, '$.input_version') END=:rendition_version))"""
                    preferred = tx.connection.execute(
                        text("SELECT job_id " + ready + interactive + order),
                        {"rendition_version": SINGLE_RENDITION_VERSION},
                    ).scalar()
                    identity = preferred or identity
            token = uid()
            tx.connection.execute(
                text("""UPDATE jobs SET state='RUNNING',attempts=attempts+1,lease_token=:token,
                lease_until=:until,lease_owner=:owner,boot_epoch=:epoch,updated_at=:t WHERE job_id=:id"""),
                {
                    "id": identity,
                    "token": token,
                    "until": time.time() + self.lease_seconds,
                    "owner": owner,
                    "epoch": self.store.epoch(tx),
                    "t": now(),
                },
            )
            job = self.get(tx, identity)
            self.store.audit(tx, "worker.state", identity, {"kind": job["kind"], "state": "RUNNING"})
            return job

    def guard(self, tx, identity, token):
        row = self.get(tx, identity)
        if (
            row["state"] != "RUNNING"
            or row["lease_token"] != token
            or row["lease_until"] < time.time()
            or row["boot_epoch"] != self.store.epoch(tx)
        ):
            raise PVIError("LEASE_LOST", "Task lease is no longer valid", 409)
        return row

    def renew_lease(self, tx, identity, token):
        self.guard(tx, identity, token)
        tx.connection.execute(
            text("UPDATE jobs SET lease_until=:until,updated_at=:t WHERE job_id=:id"),
            {"until": time.time() + self.lease_seconds, "t": now(), "id": identity},
        )

    def heartbeat(self, identity, token):
        with self.store.write() as tx:
            self.renew_lease(tx, identity, token)

    def completed(self, tx, identity, key):
        return tx.connection.execute(
            text("SELECT state FROM job_items WHERE job_id=:id AND item_key=:key"),
            {"id": identity, "key": key},
        ).scalar() in {"SUCCEEDED", "SKIPPED", "FAILED"}

    def item_state(self, tx, identity, key):
        return tx.connection.execute(
            text("SELECT state FROM job_items WHERE job_id=:id AND item_key=:key"),
            {"id": identity, "key": key},
        ).scalar()

    def item(self, tx, identity, token, key, state, code=None, asset_id=None):
        self.guard(tx, identity, token)
        tx.connection.execute(
            text("""INSERT INTO job_items(job_id,item_key,state,error_code,asset_id) VALUES(:j,:k,:s,:e,:a)
            ON CONFLICT(job_id,item_key) DO UPDATE SET state=:s,error_code=:e,asset_id=:a"""),
            {"j": identity, "k": key, "s": state, "e": code, "a": asset_id},
        )

    def checkpoint(self, tx, identity, token, data):
        self.guard(tx, identity, token)
        tx.connection.execute(
            text("UPDATE jobs SET checkpoint_json=:p,updated_at=:t WHERE job_id=:id"),
            {"p": json.dumps(data), "t": now(), "id": identity},
        )

    def finish(self, tx, identity, token, state, error=None):
        job = self.guard(tx, identity, token)
        tx.connection.execute(
            text("UPDATE jobs SET state=:s,error_json=:e,lease_token=NULL,updated_at=:t WHERE job_id=:id"),
            {"s": state, "e": json.dumps(error) if error else None, "t": now(), "id": identity},
        )
        self.store.audit(tx, "worker.state", identity,
                         {"kind": job["kind"], "state": state, "code": error.get("code") if error else None})

    def inherit_scan_items(self, tx, parent, job):
        tx.connection.execute(
            text("""INSERT INTO job_items(job_id,item_key,state,error_code,asset_id)
                SELECT :job,item_key,state,error_code,asset_id FROM job_items WHERE job_id=:parent"""),
            {"job": job, "parent": parent["job_id"]},
        )
        previous = parent["checkpoint"] or {}
        counts = {name: previous.get(name, 0) for name in ("processed", "succeeded", "failed", "skipped")}
        counts["retry_reused"] = counts["succeeded"] + counts["skipped"]
        counts["retry_attempted"] = 0
        if "total" in previous:
            counts["total"] = previous["total"]
        tx.connection.execute(
            text("UPDATE jobs SET checkpoint_json=:data WHERE job_id=:job"),
            {"job": job, "data": json.dumps(counts)},
        )

    def failed_scan_keys(self, tx, identity):
        return tx.connection.execute(
            text("SELECT item_key FROM job_items WHERE job_id=:job AND state='FAILED' ORDER BY item_key"),
            {"job": identity},
        ).scalars().all()

    def copy_successful_items(self, tx, previous_job_id, new_job_id):
        tx.connection.execute(
            text(
                "INSERT INTO job_items(job_id,item_key,state,error_code,asset_id) SELECT :new,item_key,state,error_code,asset_id FROM job_items WHERE job_id=:old AND state='SUCCEEDED'"
            ),
            {"new": new_job_id, "old": previous_job_id},
        )
