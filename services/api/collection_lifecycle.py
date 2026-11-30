"""Preview, confirm and retrieve local collection operations."""

import hashlib
import hmac
import json
import time
from typing import Literal
from uuid import UUID

from fastapi import Request
from pydantic import Field, model_validator
from sqlalchemy import text

from pvi_core.kernel.tag_types import canonical
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.collection_lifecycle import CollectionLifecycle
from pvi_core.workflows.collection_missing_cleanup import apply_missing, finish_missing, plan_missing
from pvi_core.workflows.collection_scan_cleanup import apply_cleanup, plan_cleanup, reclaim_loose_predictions
from pvi_core.workflows.collection_storage import collection_scan_coverage, collection_storage


class Selection(StrictModel):
    action: Literal["add", "remove", "rescan"]
    root: str = Field(default="", max_length=4096)
    display_name: str = Field(default="", max_length=255)
    library_id: str = Field(default="", max_length=64)

    @model_validator(mode="after")
    def check_target(self):
        if self.action in {"remove", "rescan"} and (not self.library_id or self.root or self.display_name):
            raise ValueError("Choose a registered collection")
        if self.action == "add" and (not self.root or self.library_id):
            raise ValueError("Choose a local folder")
        return self


class Confirmation(Selection):
    preview: str = Field(pattern=r"^[0-9]+\.[a-f0-9]{64}\.[a-f0-9]{64}$")


class Retry(StrictModel):
    job_id: UUID


class DesktopRetry(Retry):
    desktop_epoch: str = Field(min_length=1, max_length=128)


class CleanupSelection(StrictModel):
    kind: Literal["tags", "people", "previews", "missing"]


class CleanupConfirmation(CleanupSelection):
    preview: str = Field(pattern=r"^[0-9]+\.[a-f0-9]{64}\.[a-f0-9]{64}$")


def register_collection_lifecycle(app, c, mutate, token):
    owner = CollectionLifecycle(c)

    @app.get("/api/collections/scan-coverage")
    def scan_coverage():
        return collection_scan_coverage(c)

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
            expires, fingerprint, signed = body.preview.split(".")
            expiry = int(expires)
            if expiry < time.time() or not hmac.compare_digest(
                signed, cleanup_signature(library_id, body.kind, expiry, fingerprint)
            ):
                raise PVIError("COLLECTION_PREVIEW_STALE", "清理预览已失效，请重新预览。", 409)
            if body.kind == "missing":
                return 200, apply_missing(c, tx, str(library_id), fingerprint)
            return 200, apply_cleanup(c, tx, str(library_id), body.kind, fingerprint)

        _, result = c.store.mutate(
            request.method, request.url.path, request.headers.get("idempotency-key", ""),
            request.state.payload, action,
        )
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

    def lookup(tx, identity):
        raw = tx.connection.execute(
            text("SELECT result_json FROM collection_lifecycle WHERE operation_id=:i"),
            {"i": identity},
        ).scalar()
        if raw is None:
            raise PVIError("COLLECTION_RECEIPT_NOT_FOUND", "找不到此合集操作回执。", 404)
        result = json.loads(raw)
        for field, key in (("scan", "job_id"), ("projection", "projection_job")):
            if result[key]:
                job = c.jobs.get(tx, result[key])
                result[field] = {k: job[k] for k in ("state", "checkpoint", "error")}
                if field == "scan" and job["checkpoint"].get("failed"):
                    result[field]["failure_counts"] = dict(tx.connection.execute(text(
                        "SELECT error_code,count(*) FROM job_items WHERE job_id=:id "
                        "AND state='FAILED' AND error_code IS NOT NULL GROUP BY error_code"
                    ), {"id": job["job_id"]}).all())
        return result

    @app.post("/api/collections/lifecycle/preview")
    def preview(body: Selection):
        with c.store.read() as tx:
            view, fingerprint, *_ = owner.preview(tx, body)
        expires = int(time.time()) + 600
        return dict(view, preview=f"{expires}.{fingerprint}.{signature(body, expires, fingerprint)}")

    @app.post("/api/collections/lifecycle/confirm")
    def confirm(body: Confirmation, request: Request):
        def action(tx):
            expires, fingerprint, signed = body.preview.split(".")
            if int(expires) < time.time() or not hmac.compare_digest(
                signed, signature(body, int(expires), fingerprint)
            ):
                raise PVIError("COLLECTION_PREVIEW_STALE", "预览已过期，请重新预览。", 409)
            return 200, owner.commit(tx, body, fingerprint, request.headers["idempotency-key"])

        return mutate(request, action)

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
            return {"items": [lookup(tx, i) for i in ids]}

    @app.get("/api/collections/lifecycle/{operation}")
    def receipt(operation: str):
        with c.store.read() as tx:
            return lookup(tx, operation)

    def retry_receipt(tx, operation, job_id):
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
            job = c.tag_projection.rebuild(tx)
        else:
            if c.jobs.busy(tx, result["library_id"]):
                raise PVIError("LIBRARY_BUSY", "该合集已有入库任务。", 409)
            job = c.workflows.queue(
                tx, result["library_id"], force_verify=True, retry_of=result[key], catalog_only=True
            )
        result[key] = job["job_id"]
        result.pop("scan", None)
        result.pop("projection", None)
        tx.connection.execute(
            text("UPDATE collection_lifecycle SET result_json=:r WHERE operation_id=:i"),
            {"r": json.dumps(result), "i": operation},
        )
        return 200, result

    @app.post("/api/collections/lifecycle/{operation}/retry")
    def retry(operation: str, body: Retry, request: Request):
        return mutate(request, lambda tx: retry_receipt(tx, operation, body.job_id))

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
