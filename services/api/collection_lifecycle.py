"""Preview, confirm and retrieve local collection operations."""

import hashlib
import hmac
import json
import time
from collections import OrderedDict
from threading import Lock
from typing import Literal
from uuid import UUID

from fastapi import Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, model_validator
from sqlalchemy import text

from pvi_core.jobs.ingest_failures import FailureGroup
from pvi_core.kernel.tag_types import canonical, require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.collection_automation import OPTIONS, set_options
from pvi_core.workflows.collection_lifecycle import CollectionLifecycle
from pvi_core.workflows.collection_merge import CollectionMerge
from pvi_core.workflows.collection_missing_cleanup import apply_missing, finish_missing, plan_missing
from pvi_core.workflows.collection_scan_cleanup import apply_cleanup, plan_cleanup, reclaim_loose_predictions
from pvi_core.workflows.collection_storage import collection_scan_coverage, collection_storage
from pvi_core.workflows.collection_sync_status import directory_scope, read_sync_status
from services.api.collection_failures import failure_file, failure_groups, import_issue_counts, list_failures


class Selection(StrictModel):
    action: Literal["add", "remove", "rescan", "merge"]
    root: str = Field(default="", max_length=4096)
    display_name: str = Field(default="", max_length=255)
    library_id: str = Field(default="", max_length=64)
    target_library_id: str = Field(default="", max_length=64)
    auto_tags: bool = False
    auto_people: bool = False
    digikam_catalog: bool = False
    background: bool = False

    @model_validator(mode="after")
    def check_target(self):
        if self.background and self.action != "remove":
            raise ValueError("Only collection removal supports the background option")
        if self.digikam_catalog and self.action != "add":
            raise ValueError("Only adding a collection accepts a digiKam catalog option")
        if self.action == "merge":
            if (not self.library_id or not self.target_library_id or self.library_id == self.target_library_id
                    or not self.root or self.display_name or self.auto_tags or self.auto_people):
                raise ValueError("Choose two different collections and the moved directory")
            return self
        if self.target_library_id:
            raise ValueError("Only a merge accepts a target collection")
        if self.action in {"remove", "rescan"} and (
            not self.library_id or self.root or self.display_name or self.auto_tags or self.auto_people
        ):
            raise ValueError("Choose a registered collection")
        if self.action == "add" and (not self.root or self.library_id):
            raise ValueError("Choose a local folder")
        return self


class Confirmation(Selection):
    preview: str = Field(pattern=r"^[0-9]+\.[a-f0-9]{64}\.[a-f0-9]{64}$")


class Automation(StrictModel):
    expected_revision: int = Field(ge=1)
    auto_tags: bool
    auto_people: bool


class Retry(StrictModel):
    job_id: UUID
    failure_group: FailureGroup | None = None


class DesktopRetry(Retry):
    desktop_epoch: str = Field(min_length=1, max_length=128)


class CleanupSelection(StrictModel):
    kind: Literal["tags", "people", "previews", "missing"]


class CleanupConfirmation(CleanupSelection):
    background: bool = False
    preview: str = Field(pattern=r"^[0-9]+\.[a-f0-9]{64}\.[a-f0-9]{64}$")


def sync_phase(row, snapshot, online):
    if not row["enabled"]:
        return "DISABLED"
    if not online:
        return "WORKER_OFFLINE"
    phase = snapshot.get("phase")
    if phase == "OFFLINE":
        return phase
    full = row["full_state"]
    if full in {"QUEUED", "RUNNING"}:
        if row["last_success_at"]:
            return "FULL_SCAN_QUEUED" if full == "QUEUED" else "FULL_SCAN"
        return "WAITING_INITIAL" if full == "QUEUED" else "INITIAL_IMPORT"
    if row["state"] in {"QUEUED", "RUNNING"}:
        return "SYNC_QUEUED" if row["state"] == "QUEUED" else "SYNCING"
    if phase in {"PENDING", "RECONCILING", "RETRYING"}:
        return phase
    latest_success = row["last_success_at"] or ""
    if any(state in {"PARTIAL", "FAILED", "CANCELLED"} and date > latest_success for state, date in (
        (row["state"], row["updated_at"]), (full, row["full_updated"]),
    )):
        return "INCOMPLETE"
    if not full and not row["registered_files"] and not latest_success:
        return "WAITING_INITIAL"
    return phase or "RECONCILING"


def register_collection_lifecycle(app, c, mutate, token):
    owner = CollectionLifecycle(c)
    merger = CollectionMerge(c)
    merge_proofs = OrderedDict()
    proof_lock = Lock()

    @app.post("/api/collections/{library_id}/automation")
    def automation(library_id: UUID, body: Automation, request: Request):
        def action(tx):
            library = c.assets.library(tx, str(library_id))
            require(library["revision"] == body.expected_revision, "REVISION_CONFLICT",
                    "合集设置已变化，请刷新后重试。")
            return 200, set_options(c, tx, library, body.model_dump(include=set(OPTIONS)))

        return mutate(request, action)

    @app.get("/api/collections/sync-status")
    def sync_status():
        online = c.store.worker_online()
        observed = read_sync_status(c.settings.data_dir, c.store.epoch()) if online else {}
        with c.store.read() as tx:
            # Activity contains live work only. Match the latest-operation endpoint
            # without a status/coverage request per collection.
            partial = dict(tx.connection.exec_driver_sql("""
                SELECT library, job_id FROM (
                    SELECT json_extract(payload_json,'$.library_id') AS library,
                           job_id, state, row_number() OVER (
                               PARTITION BY json_extract(payload_json,'$.library_id') ORDER BY rowid DESC
                           ) AS position
                    FROM jobs WHERE kind='workflows.tags.collection_complete'
                ) WHERE position=1 AND state='PARTIAL'
            """).all())
            rows = tx.connection.execute(text("""
                SELECT l.library_id,l.root,l.enabled,j.state,j.updated_at,j.checkpoint_json,j.payload_json,
                    t.state AS thumbnail_state, scan.state AS full_state, scan.updated_at AS full_updated,
                    (SELECT max(q.updated_at) FROM jobs q WHERE q.library_id=l.library_id
                     AND q.kind='workflows.library_ingest' AND q.state='SUCCEEDED') AS last_success_at,
                    EXISTS(SELECT 1 FROM asset_files f WHERE f.library_id=l.library_id) AS registered_files
                FROM libraries l LEFT JOIN jobs j ON j.rowid=(
                    SELECT q.rowid FROM jobs q
                    WHERE q.library_id=l.library_id AND q.kind='workflows.library_ingest'
                      AND json_type(q.payload_json,'$.changes')='object'
                    ORDER BY q.rowid DESC LIMIT 1
                )
                LEFT JOIN jobs scan ON scan.rowid=(
                    SELECT q.rowid FROM jobs q
                    WHERE q.library_id=l.library_id AND q.kind='workflows.library_ingest'
                      AND json_type(q.payload_json,'$.changes') IS NULL
                    ORDER BY q.rowid DESC LIMIT 1
                )
                LEFT JOIN jobs t ON t.job_id=json_extract(j.checkpoint_json,'$.thumbnail_job_id')
                WHERE l.retired_at IS NULL
            """)).mappings()
            items = []
            for row in rows:
                counts = json.loads(row["checkpoint_json"] or "{}")
                snapshot = observed.get(row["library_id"], {})
                if not isinstance(snapshot, dict) or snapshot.get("root") != row["root"]:
                    snapshot = {}
                phase = sync_phase(row, snapshot, online)
                scope = {key: snapshot[key] for key in ("whole_collection", "directories", "directory_count")
                         if key in snapshot}
                if not scope.get("whole_collection") and not scope.get("directories") and row["state"] in {
                    "QUEUED", "RUNNING"
                }:
                    changes = json.loads(row["payload_json"])["changes"]
                    scope = directory_scope((*changes["upsert"], *changes["missing"]))
                items.append({key: row[key] for key in (
                    "library_id", "enabled", "state", "updated_at", "thumbnail_state", "last_success_at",
                )} | {
                    key: counts.get(key, 0) for key in ("succeeded","missing","failed")
                } | {"phase": phase, "last_checked_at": snapshot.get("last_checked_at"),
                     "partial_tag_operation": partial.get(row["library_id"]), **scope})
            return {"items": items, "catalog_revision": c.store.revision(tx),
                    "prediction_revision": c.store.revision(tx, "prediction"),
                    "people_revision": tx.connection.execute(text("SELECT revision FROM people_index")).scalar_one(),
                    "worker_online": online}

    @app.get("/api/collections/scan-coverage")
    def scan_coverage():
        return collection_scan_coverage(c)

    @app.get("/api/collections/storage-overview")
    def storage_overview():
        storage = collection_storage(c)
        return {key: value for key, value in storage.items() if key != "original_bytes"}

    @app.get("/api/collections/{library_id}/storage")
    def storage(library_id: UUID):
        return collection_storage(c, str(library_id))

    def cleanup_signature(library_id, kind, expiry, fingerprint):
        data = canonical([str(library_id), kind, expiry, fingerprint])
        return hmac.new(token.encode(), data.encode(), hashlib.sha256).hexdigest()

    @app.post("/api/collections/{library_id}/storage/cleanup/preview")
    def cleanup_preview(library_id: UUID | Literal["all"], body: CleanupSelection):
        with c.store.read() as tx:
            if body.kind == "missing":
                view, fingerprint, *_ = plan_missing(c, tx, str(library_id))
            else:
                view, fingerprint, *_ = plan_cleanup(c, tx, str(library_id), body.kind)
        expires = int(time.time()) + 600
        signed = cleanup_signature(library_id, body.kind, expires, fingerprint)
        return dict(view, preview=f"{expires}.{fingerprint}.{signed}")

    @app.post("/api/collections/{library_id}/storage/cleanup/confirm")
    def cleanup_confirm(library_id: UUID | Literal["all"], body: CleanupConfirmation, request: Request):
        def action(tx):
            if body.background and body.kind != "missing":
                raise PVIError("INVALID_INPUT", "仅缺失文件清理支持后台提交。", 422)
            expires, fingerprint, signed = body.preview.split(".")
            expiry = int(expires)
            if expiry < time.time() or not hmac.compare_digest(
                signed, cleanup_signature(library_id, body.kind, expiry, fingerprint)
            ):
                raise PVIError("COLLECTION_PREVIEW_STALE", "清理预览已失效，请重新预览。", 409)
            if body.kind == "missing":
                if body.background:
                    job = c.jobs.submit_missing_cleanup(tx, {
                        "payload_version": 1, "library": str(library_id), "fingerprint": fingerprint,
                    })
                    return 202, {"job_id": job["job_id"], "state": job["state"]}
                return 200, apply_missing(c, tx, str(library_id), fingerprint)
            return 200, apply_cleanup(c, tx, str(library_id), body.kind, fingerprint)

        status, result = c.store.mutate(
            request.method, request.url.path, request.headers.get("idempotency-key", ""),
            request.state.payload, action,
        )
        if status == 202:
            return JSONResponse(result, status_code=status)
        if body.kind == "missing":
            return finish_missing(c, str(library_id), result)
        if body.kind == "previews":
            return result
        files = result.pop("reclaim_files")
        sizes = result.pop("reclaim_sizes", None)
        added = result.pop("added_compressed_bytes", 0)
        try:
            released = reclaim_loose_predictions(c, files, sizes)
        except (OSError, PVIError):
            released = 0
        result = dict(result, released_bytes=max(0, released - added),
                      pending_reclaim_bytes=max(0, sum((sizes or {}).values()) - released))
        operation = result.pop("cleanup_operation", None)
        if operation is not None:
            with c.store.write() as tx:
                if not c.store.audit_history(tx, operation, ["tags.collection_cleanup"]):
                    c.store.audit(tx, "tags.collection_cleanup", operation, {
                        "state": "SUCCEEDED" if not result["pending_reclaim_bytes"] else "PARTIAL",
                        "collection": result["library"], "tagged_assets": result["tagged_assets"],
                        "retained_results": result["retained_results"], "released_bytes": result["released_bytes"],
                        "pending_reclaim_bytes": result["pending_reclaim_bytes"],
                    })
        return result

    def signature(selection, expiry, fingerprint):
        data = canonical([selection.model_dump(include=set(Selection.model_fields)), expiry, fingerprint])
        return hmac.new(token.encode(), data.encode(), hashlib.sha256).hexdigest()

    def saved_receipt(tx, identity):
        raw = tx.connection.execute(
            text("SELECT result_json FROM collection_lifecycle WHERE operation_id=:i"),
            {"i": identity},
        ).scalar()
        if raw is None:
            raise PVIError("COLLECTION_RECEIPT_NOT_FOUND", "找不到此合集操作回执。", 404)
        return json.loads(raw)

    def lookup(tx, identity, *, include_time=False):
        result = saved_receipt(tx, identity)
        for field, key in (("scan", "job_id"), ("projection", "projection_job")):
            if result[key]:
                job = c.jobs.get(tx, result[key])
                result[field] = {k: job[k] for k in ("state", "checkpoint", "error")}
                if field == "scan" and job["kind"] == "workflows.library_ingest" and job["state"] in {"PARTIAL", "FAILED"}:
                    result[field]["current_issues"] = import_issue_counts(tx, job["job_id"])
                    retry_scope = c.jobs.retry_scope(tx, job)
                    if retry_scope is not None:
                        result[field]["retryable_count"] = len(retry_scope["keys"])
                        result[field]["retry_blocked"] = retry_scope["blocked"]
                if field == "scan" and job["checkpoint"].get("failed"):
                    result[field]["failure_counts"] = dict(tx.connection.execute(text(
                        "SELECT error_code,count(*) FROM job_items WHERE job_id=:id "
                        "AND state='FAILED' GROUP BY error_code"
                    ), {"id": job["job_id"]}).all())
                    counts = result[field]["failure_counts"]
                    result[field]["failure_groups"] = failure_groups(counts)
                    if None in counts:
                        counts["UNKNOWN_FAILURE"] = counts.pop(None)
        if compact_id := result.get("scan", {}).get("checkpoint", {}).get("thumbnail_job_id"):
            compact = c.jobs.get(tx, compact_id)
            result["thumbnail_compaction"] = {k: compact[k] for k in ("state", "checkpoint", "error")}
        if include_time:
            if result["kind"] == "merge":
                result.pop("items", None)
            result["created_at"] = tx.connection.execute(
                text("SELECT created_at FROM collection_lifecycle WHERE operation_id=:id"), {"id": identity}
            ).scalar()
        return result

    @app.get("/api/collections/{library_id}/merge-candidates")
    def merge_candidates(library_id: UUID):
        with c.store.read() as tx:
            return {"items": merger.candidates(tx, str(library_id))}

    @app.post("/api/collections/lifecycle/preview")
    def preview(body: Selection):
        proofs = None
        if body.action == "merge":
            source, target, root = merger.snapshot(body)
            with c.assets.verify_root_mapping(source, str(root), max_seconds=600, pin_files=False,
                                              evidence={}) as mapping:
                proofs = mapping["proofs"]
                with c.store.read() as tx:
                    view, fingerprint = merger.plan(tx, body, source, target, root, mapping)
        else:
            with c.store.read() as tx:
                view, fingerprint, *_ = owner.preview(tx, body)
        expires = int(time.time()) + (1800 if body.action == "merge" else 600)
        proof_token = f"{expires}.{fingerprint}.{signature(body, expires, fingerprint)}"
        if proofs:
            with proof_lock:
                merge_proofs[proof_token] = proofs
                merge_proofs.move_to_end(proof_token)
                if len(merge_proofs) > 4:
                    merge_proofs.popitem(last=False)
        return dict(view, preview=proof_token)

    @app.post("/api/collections/lifecycle/confirm")
    def confirm(body: Confirmation, request: Request):
        def verified_fingerprint():
            expires, fingerprint, signed = body.preview.split(".")
            if int(expires) < time.time() or not hmac.compare_digest(
                signed, signature(body, int(expires), fingerprint)
            ):
                raise PVIError("COLLECTION_PREVIEW_STALE", "预览已过期，请重新预览。", 409)
            return fingerprint

        if body.action == "remove" and body.background:
            def enqueue(tx):
                confirmed_scope = verified_fingerprint()
                key = request.headers["idempotency-key"]
                library = c.assets.library(tx, body.library_id)
                require(not library["retired_at"], "COLLECTION_PREVIEW_STALE", status=409)
                pending = tx.connection.execute(text("""
                    SELECT json_extract(payload_json,'$.operation') FROM jobs WHERE kind='workflows.collection_remove'
                      AND state IN ('QUEUED','RUNNING') AND json_extract(payload_json,'$.selection.library_id')=:lib
                """), {"lib": body.library_id}).scalar()
                if pending:
                    return 202, lookup(tx, pending)
                job = c.jobs.submit_collection_remove(tx, {"selection": body.model_dump(exclude={"preview"}),
                    "root_key": library["root_key"], "confirmed_scope": confirmed_scope, "operation": key})
                result = {"kind": "remove", "root": library["root"], "blockers": [], "libraries": [library],
                          "operation_id": key, "library_id": body.library_id, "job_id": job["job_id"],
                          "projection_job": None, "counts": {}}
                tx.connection.execute(text("INSERT INTO collection_lifecycle VALUES(:id,'remove',:lib,:data,:t)"),
                                      {"id": key, "lib": body.library_id, "data": json.dumps(result),
                                       "t": job["created_at"]})
                return 202, result
            return mutate(request, enqueue)

        if body.action != "merge":
            return mutate(request, lambda tx: (
                200, owner.commit(tx, body, verified_fingerprint(), request.headers["idempotency-key"])
            ))

        key = request.headers.get("idempotency-key", "")
        replay_args = (request.method, request.url.path, key, request.state.payload)
        replayed = c.store.replay(*replay_args)
        if not replayed:
            verified_fingerprint()
            try:
                source, target, root = merger.snapshot(body)
                with proof_lock:
                    evidence = merge_proofs.get(body.preview, {})
                with c.assets.verify_root_mapping(source, str(root), max_seconds=600, evidence=evidence) as mapping:
                    return mutate(request, lambda tx: (200, merger.commit(
                        tx, body, source, target, root, mapping, verified_fingerprint(), key
                    )))
            except PVIError:
                replayed = c.store.replay(*replay_args)
                if not replayed:
                    raise
        status, result = replayed
        return JSONResponse(result, status_code=status)

    @app.get("/api/collections/lifecycle")
    def recent():
        with c.store.read() as tx:
            ids = (
                tx.connection.execute(
                    text("SELECT operation_id FROM collection_lifecycle ORDER BY rowid DESC LIMIT 25")
                )
                .scalars()
                .all()
            )
            return {"items": [lookup(tx, i, include_time=True) for i in ids]}

    @app.get("/api/collections/lifecycle/{operation}")
    def receipt(operation: str):
        with c.store.read() as tx:
            return lookup(tx, operation)

    def current_scan(tx, operation, job_id):
        result = saved_receipt(tx, str(operation))
        require(result["job_id"] == str(job_id), "COLLECTION_SCAN_CHANGED", "入库任务状态已变化，请刷新。")
        return result, c.jobs.get(tx, str(job_id))

    @app.get("/api/collections/lifecycle/{operation}/failures")
    def scan_failures(operation: UUID, job_id: UUID, group: FailureGroup,
                      after: str = Query("", max_length=32768), limit: int = Query(40, ge=1, le=100)):
        with c.store.read() as tx:
            result, job = current_scan(tx, operation, job_id)
            return list_failures(c, tx, job, result["root"], group, after, limit)

    @app.get("/api/collections/lifecycle/{operation}/failure-file")
    def locate_failure(operation: UUID, job_id: UUID, key: str = Query(..., max_length=32768)):
        with c.store.read() as tx:
            _, job = current_scan(tx, operation, job_id)
            return failure_file(c, tx, job, key)

    def retry_receipt(tx, operation, job_id, failure_group=None):
        result = lookup(tx, operation)
        key, label = (
            ("projection_job", "projection")
            if result["projection_job"] == str(job_id)
            else ("job_id", "scan")
        )
        if result[key] != str(job_id) or result[label]["state"] not in {
            "FAILED",
            "PARTIAL",
            "CANCELLED",
        }:
            raise PVIError("COLLECTION_SCAN_CHANGED", "入库任务状态已变化，请刷新。", 409)
        if key == "projection_job":
            require(failure_group is None, "COLLECTION_SCAN_CHANGED", "请从入库任务的失败明细重试。")
            job = c.tag_projection.rebuild(tx)
        else:
            if c.jobs.busy(tx, result["library_id"]):
                raise PVIError("LIBRARY_BUSY", "该合集已有入库任务。", 409)
            job = c.workflows.queue(
                tx, result["library_id"], force_verify=True, retry_of=result[key], catalog_only=True,
                failure_group=failure_group,
            )
        result[key] = job["job_id"]
        result.pop("scan", None)
        result.pop("projection", None)
        result.pop("thumbnail_compaction", None)
        tx.connection.execute(
            text("UPDATE collection_lifecycle SET result_json=:r WHERE operation_id=:i"),
            {"r": json.dumps(result), "i": operation},
        )
        return 200, result

    @app.post("/api/collections/lifecycle/{operation}/retry")
    def retry(operation: str, body: Retry, request: Request):
        return mutate(request, lambda tx: retry_receipt(tx, operation, body.job_id, body.failure_group))

    @app.post("/api/runtime/retry-collection")
    def retry_from_desktop(body: DesktopRetry, request: Request):
        def action(tx):
            if (request.headers.get("origin") or body.desktop_epoch != c.store.epoch(tx)
                    or (c.settings.data_dir / "runtime/stop.request").exists()):
                raise PVIError("RETRY_CONTEXT", "后台已变化，请刷新。", 409)
            row = next((job for job in c.jobs.desktop_activity(tx)["retryable"]
                        if job["job_id"] == str(body.job_id) and job["operation"]), None)
            if not row:
                raise PVIError("COLLECTION_SCAN_CHANGED", "入库任务状态已变化，请刷新。", 409)
            return retry_receipt(tx, row["operation"], body.job_id)

        return mutate(request, action)
