import base64
import hashlib
import json
import os
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import bindparam, text

from pvi_core.jobs import paused_permit
from pvi_core.jobs.ingest_failures import failure_query
from pvi_core.jobs.public import (
    COLLECTION_FOLLOWUP,
    DIGIKAM_THUMBNAIL_REUSE,
    SCOPE_PREPARE,
    SCOPE_RETRY_ERRORS,
    SCOPED_INGEST,
    THUMBNAIL_COMPACTION,
)
from pvi_core.kernel.rendition_jobs import VERSION as SINGLE_RENDITION_VERSION
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.platform.file_safety import has_link, path_key

TERMINAL = {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}
QUEUE_PRIORITY = f"""CASE
    WHEN kind='workflows.tags.source_set_build'
      AND json_extract(payload_json,'$.purpose')='collection_tag_publication' THEN -1
    WHEN kind='{DIGIKAM_THUMBNAIL_REUSE}' THEN 1
    WHEN kind IN ('workflows.collection_remove','workflows.collection_missing_cleanup','workflows.tags.collection_complete') THEN 1
    WHEN kind='{THUMBNAIL_COMPACTION}' THEN 2 ELSE 0 END"""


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

    def submit_collection_followup(self, tx, payload, retry_of=None):
        return self._submit_kind(tx, COLLECTION_FOLLOWUP, payload, retry_of)

    def submit_missing_cleanup(self, tx, payload):
        return self._submit_kind(tx, "workflows.collection_missing_cleanup", payload)

    def submit_collection_remove(self, tx, payload):
        return self._submit_kind(tx, "workflows.collection_remove", payload)

    def submit_digikam_import(self, tx, payload):
        return self._submit_kind(tx, "workflows.digikam_import", payload)

    def submit_thumbnail_compaction(self, tx, payload):
        return self._submit_kind(tx, THUMBNAIL_COMPACTION, payload)

    def submit_digikam_thumbnail_reuse(self, tx, payload):
        return self._submit_kind(tx, DIGIKAM_THUMBNAIL_REUSE, payload)

    def yield_thumbnail_compaction(self, tx, identity, token):
        self.yield_claim(tx, identity, token, expected_kind=THUMBNAIL_COMPACTION)

    def yield_claim(self, tx, identity, token, *, expected_kind=None, page_committed=False):
        job = self.get(tx, identity)
        self._validate_lease(tx, job, token, release=True)
        if expected_kind is not None and job["kind"] != expected_kind:
            raise PVIError("HANDLER_UNAVAILABLE", "Unexpected job kind for yielding a lease", 409)
        if job["kind"]==paused_permit.OP and job["checkpoint"].get("phase") in {"AWAITING_REVIEW","REVIEW_FAILED"}:
            paused_permit.clear_root(tx,identity)
        if job["cancel_requested"]:
            self.finish(tx, identity, token, "CANCELLED")
            return
        # A long scan may lose leases on independent pages. Limit consecutive
        # failures on one page without exhausting the budget for the entire scan.
        reset = page_committed and job["kind"] == paused_permit.OP
        tx.connection.execute(text("""
            UPDATE jobs SET state='QUEUED',attempts=CASE WHEN :reset THEN 0 ELSE MAX(attempts-1,0) END,
            lease_token=NULL,updated_at=:t
            WHERE job_id=:id
        """), {"id": identity, "t": now(), "reset": reset})

    def submit_collection_tags(self, tx, payload, *, retry_of=None):
        return self._submit_kind(tx, "workflows.tags.collection_complete", payload, retry_of)

    def cancel_tag_children(self, tx, identity):
        tx.connection.exec_driver_sql("""
            UPDATE jobs SET cancel_requested=1, state=CASE WHEN state='QUEUED' THEN 'CANCELLED' ELSE state END,
                updated_at=? WHERE state IN ('RUNNING','QUEUED') AND job_id IN
                (SELECT substr(item_key,7) FROM job_items WHERE job_id=? AND item_key BETWEEN 'child:' AND 'child;')
        """,(now(),identity))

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
        job = self._submit_kind(tx, SCOPED_INGEST, payload, retry_of)
        tx.connection.execute(
            text("UPDATE jobs SET library_id=:l WHERE job_id=:j"), {"l": library_id, "j": job["job_id"]}
        )
        return self.get(tx, job["job_id"])

    def submit_scope(self, tx, library_id, payload):
        if self.busy(tx, library_id):
            raise PVIError("LIBRARY_BUSY", "A library task is already queued or running", 409)
        job = self._submit_kind(tx, SCOPE_PREPARE, payload)
        tx.connection.execute(
            text("UPDATE jobs SET library_id=:l WHERE job_id=:j"), {"l": library_id, "j": job["job_id"]}
        )
        return self.get(tx, job["job_id"])

    def cancel_prepared_scope(self, tx, job_id):
        job = self.get(tx, job_id)
        if job["kind"] != SCOPE_PREPARE or job["state"] != "SUCCEEDED":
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
        self.ingest_limit = 2 * 1024**3
        self.max_pixels = 40_000_000

    def busy(self, tx, library_id):
        return tx.connection.execute(
            text("SELECT job_id FROM jobs WHERE library_id=:id AND state IN ('QUEUED','RUNNING') LIMIT 1"),
            {"id": library_id},
        ).scalar()

    def submit(self, tx, library_id, payload, retry_of=None):
        from pvi_core.kernel.people_move_reservation import require_unreserved_libraries

        require_unreserved_libraries(tx, (library_id,))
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
        if d["kind"] == SCOPED_INGEST:
            d["stage"] = "SCAN"
            d["stages"] = [{"name": "SCAN", "state": d["state"]}]
        if d["kind"] == SCOPE_PREPARE:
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
                "allowed": d["kind"] not in SCOPE_RETRY_ERRORS
                and d["kind"] not in {
                    "workflows.tags.collection_complete",
                    "assets.selection_prepare",
                    "assets.organization_batch",
                    "assets.member_selection_prepare",
                    "collections.manual_members",
                }
                and d["state"] in {"PARTIAL", "FAILED", "CANCELLED"}
            },
        }
        return d

    def retry_scope(self, tx, job):
        """None identifies incomplete discovery; a dict describes a completed scan."""
        checkpoint = job["checkpoint"]
        if ("total" not in checkpoint or checkpoint.get("processed") != checkpoint["total"]
                or checkpoint.get("stage") == "COMPACT_THUMBNAILS"):
            return None
        lib = tx.connection.execute(text("SELECT root,enabled,retired_at FROM libraries WHERE library_id=:lib"),
                                    {"lib": job["library_id"]}).one()
        from pvi_core.assets.raster import EXTENSIONS, first_frame_supported, source_pixel_limit
        eligible = []
        blocked = {}
        root = Path(lib.root)
        failures = tx.connection.execute(text("""
                SELECT item_key,error_code,details_json FROM job_items WHERE job_id=:id AND state='FAILED'
                ORDER BY item_key"""), {"id": job["job_id"]}).all()
        paths = {key: json.loads(raw or "{}").get("path") or
                 (key[9:] if key.startswith("SCANPATH:") else None) for key, _, raw in failures}
        # Old SCAN keys contain a case-sensitive hash of the original path.
        unknown = {key for key, rel in paths.items() if rel is None and key.startswith("SCAN:")}
        if unknown and lib.enabled and not lib.retired_at and not has_link(root):
            for folder, dirs, names in os.walk(root):
                dirs[:] = [name for name in dirs if not has_link(Path(folder) / name)]
                for name in names:
                    candidate = Path(folder) / name
                    key = "SCAN:" + hashlib.sha256(str(candidate).encode()).hexdigest()
                    if key in unknown:
                        paths[key] = candidate.relative_to(root).as_posix()
                        unknown.remove(key)
                if not unknown:
                    break
        for key, code, raw in failures:
            rel = paths[key]
            reason = None
            if not lib.enabled or lib.retired_at:
                reason = "合集已停用或移除"
            elif not rel:
                reason = "旧记录路径缺失或不可访问"
            else:
                relative = Path(rel)
                path = root / relative
                try:
                    if (relative.anchor or ".." in relative.parts or has_link(path)
                            or not path.resolve().is_relative_to(root.resolve())):
                        reason = "路径不可用"
                    else:
                        info = path.stat()
                        row = tx.connection.execute(text(
                            "SELECT status,size,mtime_ns,asset_id FROM asset_files WHERE library_id=:lib AND normalized_path=:p"
                        ), {"lib": job["library_id"], "p": path_key(path)}).first()
                        unchanged = row and (row.size,row.mtime_ns)==(info.st_size,info.st_mtime_ns)
                        ext = path.suffix.lower().lstrip(".")
                        if unchanged and row.status == "AVAILABLE" and row.asset_id:
                            reason = "后来已入库"
                        elif not stat.S_ISREG(info.st_mode):
                            reason = "路径不可用"
                        elif info.st_size > self.ingest_limit:
                            reason = "超过当前大小上限"
                        elif (code == "PIXEL_LIMIT_EXCEEDED" and unchanged and
                              (json.loads(raw or "{}").get("source_pixels") or 0) > source_pixel_limit(self.max_pixels)):
                            reason = "超过当前像素上限"
                        elif ext not in EXTENSIONS:
                            reason = "不支持的格式"
                        elif code == "ANIMATED_IMAGE_UNSUPPORTED" and unchanged and not first_frame_supported(ext):
                            reason = "不支持的动画格式"
                except OSError:
                    reason = "文件缺失或不可访问"
            if reason:
                blocked[reason] = blocked.get(reason, 0) + 1
            else:
                eligible.append(key)
        return {"keys": eligible, "blocked": blocked}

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
                AND l.enabled=1 AND l.retired_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM jobs child WHERE child.retry_of=j.job_id)
                -- Retire a stale desktop prompt only for an unstarted routine scan.
                -- A later sync is not evidence that specific failed files were repaired.
                AND NOT (
                    j.state='CANCELLED' AND j.cancel_requested=1 AND j.attempts=0
                    AND j.retry_of IS NULL AND j.checkpoint_json='{}'
                    AND json_extract(j.payload_json, '$.catalog_only') IS 1
                    AND json_extract(j.payload_json, '$.force_verify') IS 0
                    AND json_type(j.payload_json, '$.changes') IS NULL
                    AND json_extract(j.payload_json, '$.digikam_materialize') IS NOT 1
                    AND NOT EXISTS (SELECT 1 FROM job_items i WHERE i.job_id=j.job_id)
                    AND EXISTS (
                        SELECT 1 FROM jobs later
                        WHERE later.library_id=j.library_id AND later.kind=j.kind
                            AND later.created_at>=j.updated_at AND later.rowid>j.rowid
                            AND later.state='SUCCEEDED'
                            AND later.retry_of IS NULL
                            AND json_extract(later.payload_json, '$.catalog_only')=1
                    )
                )
            ORDER BY j.created_at DESC, j.job_id DESC
        """)).mappings().all()
        items = []
        for row in retryable:
            scope = self.retry_scope(tx, self.get(tx, row["job_id"]))
            if scope is None or scope["keys"]:
                items.append(dict(row) if scope is None else dict(row, retryable_count=len(scope["keys"])))
            if len(items) == 20:
                break
        return {"active": active, "retryable": items}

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

    @staticmethod
    def _item_scope(job_id, after, exclude_successes_from, candidate_receipts):
        where = "i.job_id=:j AND i.item_key>:a"
        args = {"j": job_id, "a": after}
        if candidate_receipts:
            where += """
                AND CASE WHEN json_valid(i.details_json)
                    THEN json_extract(i.details_json,'$.thumbnail_candidate') END=1
            """
        if exclude_successes_from:
            where += """ AND NOT EXISTS(SELECT 1 FROM job_items prior
                WHERE prior.job_id=:prior AND prior.item_key=i.item_key AND prior.state='SUCCEEDED')"""
            args["prior"] = exclude_successes_from
        return where, args

    def items(self, tx, job_id, after="", limit=50, states=None, *, exclude_successes_from=None,
              candidate_receipts=False):
        self.get(tx, job_id)
        where, args = self._item_scope(job_id, after, exclude_successes_from, candidate_receipts)
        args["n"] = limit + 1
        if states:
            where += " AND i.state IN :states"
            args["states"] = states
        statement = text(f"""
            SELECT i.job_id,i.item_key,i.state,i.error_code,i.asset_id FROM job_items i
            WHERE {where} ORDER BY i.item_key LIMIT :n
        """)
        if states:
            statement = statement.bindparams(bindparam("states", expanding=True))
        rows = [dict(r) for r in tx.connection.execute(statement, args).mappings()]
        return {
            "items": rows[:limit],
            "next_cursor": rows[limit - 1]["item_key"] if len(rows) > limit else None,
        }

    def thumbnail_compaction_page(self, tx, payload, after, limit, *, summarize=False):
        where, args = self._item_scope(payload["ingest_id"], after, payload.get("retry_parent"),
                                       bool(payload.get("candidate_receipts")))
        scope = f"""
            FROM job_items i JOIN assets a USING(asset_id)
            WHERE {where} AND i.state='SUCCEEDED'
        """
        local = "(a.thumbnail_ref GLOB 'thumb-v1-*/*.png' OR a.thumbnail_ref GLOB 'thumb-v1-*/*.webp')"
        external_count = "count(DISTINCT a.asset_id) FILTER (WHERE a.thumbnail_ref GLOB 'digikam-v1-*/*.png')"
        if summarize:
            local_count, excluded = tx.connection.execute(text(f"""
                SELECT count(*) FILTER (WHERE {local}), {external_count} {scope}
            """), args).one()
            if not local_count:
                return [], False, excluded
        keys = tx.connection.execute(text(f"""
            SELECT i.item_key {scope} AND {local} ORDER BY i.item_key LIMIT :limit
        """), {**args, "limit": limit + 1}).scalars().all()
        more = len(keys) > limit
        if more:
            scope += " AND i.item_key<=:end"
            args["end"] = keys[limit - 1]
        excluded = tx.connection.execute(text(f"SELECT {external_count} {scope}"), args).scalar_one()
        return keys[:limit], more, excluded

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
            if job["kind"] == "people.scan" and job["state"] == "QUEUED":
                self._record_people_cancellation(tx, job)
            if job["kind"]=="workflows.tags.collection_complete":
                self.cancel_tag_children(tx,job_id)
            tx.connection.execute(
                text(
                    "UPDATE jobs SET cancel_requested=1,state=CASE WHEN state='QUEUED' THEN 'CANCELLED' ELSE state END,"
                    "updated_at=:t WHERE job_id=:j"
                ),
                {"j": job_id, "t": now()},
            )
        paused_permit.clear_root(tx,job_id)
        return self.get(tx, job_id)

    @staticmethod
    def _record_people_cancellation(tx, job):
        cp = job["checkpoint"]
        cp.update(last_interruption="TASK_CANCELLED", interrupted_stage=cp.get("stage", "PEOPLE_SELECT"))
        tx.connection.exec_driver_sql(
            "UPDATE jobs SET checkpoint_json=? WHERE job_id=?", (json.dumps(cp), job["job_id"])
        )

    def background_paused(self, tx):
        return bool(tx.connection.execute(text("SELECT 1 FROM app_state WHERE name='background-paused'")).scalar())

    def set_background_paused(self, tx, paused):
        if not paused and self.background_paused(tx):
            tx.connection.exec_driver_sql("INSERT OR REPLACE INTO app_state VALUES('tag-scan-active-since',?)", (now(),))
        paused_permit.clear(tx)
        if paused:
            tx.connection.execute(text("INSERT OR IGNORE INTO app_state(name,value) VALUES('background-paused','1')"))
        else:
            tx.connection.execute(text("DELETE FROM app_state WHERE name='background-paused'"))

    def next_ready(self, tx, *, people_job=None, _allowed=None):
        if self.background_paused(tx) and not _allowed:
            return None
        ready = """FROM jobs WHERE state='QUEUED' AND NOT EXISTS
                   (SELECT 1 FROM app_state WHERE name='tag-scan-held:'||jobs.job_id)
                   AND (kind!='workflows.tags.collection_complete' OR
                        coalesce(json_extract(checkpoint_json,'$.phase'),'') NOT IN ('AWAITING_REVIEW','REVIEW_FAILED'))
                   AND (kind NOT IN ('workflows.collection_remove','workflows.tags.collection_complete') OR NOT EXISTS (
                       SELECT 1 FROM json_each(jobs.checkpoint_json,'$.waiting_job_ids') dep
                       JOIN jobs pending ON pending.job_id=dep.value
                       WHERE pending.state IN ('QUEUED','RUNNING')))"""
        order = f" ORDER BY {QUEUE_PRIORITY},created_at,job_id LIMIT 1"
        if people_job is not None:
            ready += " AND kind='people.scan' AND job_id=:people"
        params = {"people": people_job}
        if _allowed is not None:
            ready += " AND job_id IN (SELECT value FROM json_each(:allowed)) AND cancel_requested=0"
            params["allowed"] = json.dumps(_allowed)
        oldest = tx.connection.execute(text("SELECT job_id,created_at " + ready + order), params).first()
        if oldest is None:
            return None
        identity = oldest.job_id
        if self.interactive_aging_seconds and people_job is None and _allowed is None:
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
        return identity

    def recover_claims(self, tx, *, only=None):
        scope = "" if only is None else " AND job_id IN (SELECT value FROM json_each(:only))"
        params = {"max": self.max_attempts, "clock": time.time(), "t": now(),
                  "epoch": self.store.epoch(tx), "only": json.dumps(only)}
        lost = tx.connection.execute(text("""
            SELECT job_id,cancel_requested,attempts,boot_epoch,checkpoint_json FROM jobs
            WHERE kind='people.scan' AND state='RUNNING'
              AND (lease_until<:clock OR boot_epoch IS NOT :epoch)""" + scope), params).all()
        for jid, cancelled, attempts, epoch, raw in lost:
            reason = "SERVICE_RESTART" if epoch != params["epoch"] else "LEASE_EXPIRED"
            if cancelled:
                reason = "TASK_CANCELLED"
            cp = json.loads(raw or "{}")
            cp.update(last_interruption=reason, interrupted_stage=cp.get("stage", "PEOPLE_SELECT"))
            state = "CANCELLED" if cancelled else "FAILED" if attempts >= self.max_attempts else "QUEUED"
            error = None
            if state != "QUEUED":
                error = json.dumps(dict(code="TASK_CANCELLED" if cancelled else reason,
                                        message="已取消人物扫描" if cancelled else "人物扫描连续中断，已保留检测回执",
                                        stage=cp["interrupted_stage"]))
            tx.connection.exec_driver_sql(
                "UPDATE jobs SET checkpoint_json=?,error_json=? WHERE job_id=?", (json.dumps(cp), error, jid)
            )
            self.store.audit(tx, "worker.state", jid, dict(kind="people.scan", state=state,
                             code="TASK_CANCELLED" if cancelled else reason, stage=cp["interrupted_stage"]))
        tx.connection.execute(
            text("""UPDATE jobs SET state=CASE WHEN cancel_requested=1 THEN 'CANCELLED'
            WHEN attempts>=:max THEN 'FAILED' ELSE 'QUEUED' END,lease_token=NULL,updated_at=:t
            WHERE state='RUNNING' AND (lease_until<:clock OR boot_epoch IS NOT :epoch)""" + scope),
            params,
        )

    def claim(self, owner, *, prefer_gpu_pair=False, people_job=None, selective=False):
        with self.store.write() as tx:
            permit=None
            allowed=None
            if selective:
                permit=paused_permit.current(tx,self.store.epoch(tx))
                if not permit or permit["worker"]!=owner:
                    return None
                allowed=paused_permit.eligible(self,tx,permit)
                if not allowed:
                    paused_permit.clear(tx)
                    return None
                self.recover_claims(tx,only=allowed)
                prefer_gpu_pair=False
            else:
                self.recover_claims(tx)
            identity = self.next_ready(tx, people_job=people_job, _allowed=allowed)
            if identity is None:
                return None
            paired = None
            if prefer_gpu_pair and people_job is None:
                paired = self.queued_gpu_for_people(tx, identity)
                if paired:
                    identity, paired = paired, identity
            token = (f"permit-{permit['id']}-" if permit else "") + uid()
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
            if job["kind"] not in {DIGIKAM_THUMBNAIL_REUSE, THUMBNAIL_COMPACTION,"workflows.tags.collection_complete"} or not job["checkpoint"]:
                self.store.audit(tx, "worker.state", identity, {"kind": job["kind"], "state": "RUNNING"})
            if permit:
                job["paused_permit"]=permit["id"]
                if not job["checkpoint"] or job["kind"]!=paused_permit.OP:
                    self.store.audit(tx,"jobs.paused_claim",identity,{"root":permit["root"],"stage":permit["stage"]})
            if paired:
                job["paired_people_job"] = paired
            return job

    def queued_gpu_for_people(self, tx, identity):
        return tx.connection.execute(text("""
            SELECT tag.job_id FROM jobs people
            JOIN tag_prediction_runs run ON CASE WHEN json_valid(run.manifest_json)
                THEN json_array_length(run.manifest_json,'$.library_ids')=1 ELSE 0 END
            JOIN jobs tag ON tag.job_id=run.job_id AND tag.kind='workflows.tags.predict' AND tag.state='QUEUED'
            JOIN tag_run_device_state device ON device.run_id=run.run_id
            JOIN tag_execution_recipes recipe ON recipe.execution_recipe_id=device.active_recipe_id
            WHERE people.job_id=:people AND people.kind='people.scan'
              AND CASE WHEN json_valid(people.payload_json) AND json_valid(run.manifest_json)
                       THEN json_extract(people.payload_json,'$.auto_library_id')=
                            json_extract(run.manifest_json,'$.library_ids[0]') ELSE 0 END
              AND CASE WHEN json_valid(recipe.recipe_json)
                       THEN json_extract(recipe.recipe_json,'$.device')='cuda:0' ELSE 0 END
              AND device.fallback_reason IS NULL
              AND NOT EXISTS (SELECT 1 FROM app_state WHERE name='tag-scan-held:'||tag.job_id)
            ORDER BY tag.created_at,tag.job_id LIMIT 1
        """), {"people": identity}).scalar()

    def guard(self, tx, identity, token):
        row = self.get(tx, identity)
        self._validate_lease(tx, row, token)
        return row

    def cancellation_requested(self, tx, identity, token):
        row = tx.connection.execute(text(
            "SELECT job_id,state,lease_token,lease_until,boot_epoch,cancel_requested FROM jobs WHERE job_id=:id"
        ), {"id": identity}).mappings().first()
        if row is None:
            raise PVIError("JOB_NOT_FOUND", "Task not found", 404)
        self._validate_lease(tx, row, token)
        return bool(row["cancel_requested"])

    def _validate_lease(self, tx, row, token, *, release=False):
        if (
            row["state"] != "RUNNING"
            or row["lease_token"] != token
            or row["lease_until"] < time.time()
            or row["boot_epoch"] != self.store.epoch(tx)
        ):
            raise PVIError("LEASE_LOST", "Task lease is no longer valid", 409)

        if not release and token.startswith("permit-") and not self.permitted_lease(tx,row["job_id"],token):
            raise PVIError("LEASE_LOST","指定任务放行已失效",409)

    def permitted_lease(self,tx,identity,token):
        permit=paused_permit.current(tx,self.store.epoch(tx))
        return bool(permit and token.startswith("permit-"+permit["id"]+"-")
                    and identity in paused_permit.eligible(self,tx,permit))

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

    def item(self, tx, identity, token, key, state, code=None, asset_id=None, *, details=None):
        self.guard(tx, identity, token)
        tx.connection.execute(
            text("""INSERT INTO job_items(job_id,item_key,state,error_code,asset_id,details_json)
            VALUES(:j,:k,:s,:e,:a,:d) ON CONFLICT(job_id,item_key)
            DO UPDATE SET state=:s,error_code=:e,asset_id=:a,details_json=:d"""),
            {"j": identity, "k": key, "s": state, "e": code, "a": asset_id,
             "d": json.dumps(details) if details else None},
        )

    def checkpoint(self, tx, identity, token, data):
        self.cancellation_requested(tx, identity, token)
        tx.connection.execute(
            text("""UPDATE jobs SET checkpoint_json=:p,updated_at=:t,
                attempts=CASE WHEN kind='people.scan' AND attempts>1 AND :completed >
                    max(coalesce(json_extract(checkpoint_json,'$.previous_scanned'),0),
                        coalesce(json_extract(checkpoint_json,'$.scanned'),0))
                    THEN 1 ELSE attempts END WHERE job_id=:id"""),
            {"p": json.dumps(data), "t": now(), "id": identity, "completed": data.get("scanned", 0)},
        )

    def finish(self, tx, identity, token, state, error=None):
        job = self.get(tx, identity)
        self._validate_lease(tx,job,token,release=(state=="CANCELLED" and job["cancel_requested"]))
        if job["kind"] == "people.scan" and state == "CANCELLED":
            self._record_people_cancellation(tx, job)
        tx.connection.execute(
            text("UPDATE jobs SET state=:s,error_json=:e,lease_token=NULL,updated_at=:t WHERE job_id=:id"),
            {"s": state, "e": json.dumps(error) if error else None, "t": now(), "id": identity},
        )
        paused_permit.clear_root(tx,identity)
        self.store.audit(tx, "worker.state", identity,
                         {"kind": job["kind"], "state": state, "code": error.get("code") if error else None})

    def inherit_scan_items(self, tx, parent, job):
        tx.connection.execute(
            text("""INSERT INTO job_items(job_id,item_key,state,error_code,asset_id,details_json)
                SELECT :job,item_key,state,error_code,asset_id,details_json FROM job_items WHERE job_id=:parent"""),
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

    def failed_scan_keys(self, tx, identity, group=None, parent=None):
        if group:
            return tx.connection.execute(failure_query("""
                SELECT i.item_key FROM job_items i JOIN job_items old
                ON old.job_id=:parent AND old.item_key=i.item_key
                WHERE i.job_id=:job AND i.state='FAILED' AND old.state='FAILED' AND
                """, group, alias="old.", tail=" ORDER BY i.item_key"),
                {"job": identity, "parent": parent}).scalars().all()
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
