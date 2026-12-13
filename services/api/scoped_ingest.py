from typing import Literal

from fastapi import Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, field_validator, model_validator

from pvi_core.assets.scope_types import Selection
from pvi_core.assets.scope_types import relative_path as validate_relative_path
from pvi_core.kernel.ingest_handoff import validate_source_context
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.vision.model_process import managed_pixai


class EnablePixai(StrictModel):
    expected_projection: str = Field(min_length=1, max_length=128)
    replace_legacy: bool = False
    upgrade_runtime: bool = False


class Browse(StrictModel):
    relative_path: str = ""
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=200)

    _path = field_validator("relative_path")(validate_relative_path)


class Prepare(StrictModel):
    library_id: str
    expected_library_revision: int = Field(ge=1)
    selection: Selection


class ScanRequest(StrictModel):
    scopes: list[Prepare] = Field(min_length=1)
    expected_source_context: dict


class Revision(StrictModel):
    expected_revision: int = Field(ge=1)


class Estimate(StrictModel):
    source_ids: list[str] = Field(min_length=1, max_length=2)


class PauseScan(StrictModel):
    paused: bool


class PublishReview(StrictModel):
    review: str = Field(pattern="^[0-9a-f]{64}$")


class Accept(Revision):
    publish_after_scan: bool = False
    preparation_id: str
    manifest_hash: str = Field(pattern="^[0-9a-f]{64}$")
    mode: Literal["IMPORT_ONLY", "IMPORT_AND_TAGS"] = "IMPORT_ONLY"
    expected_source_context: dict | None = None

    @model_validator(mode="after")
    def context_required(self):
        if (self.mode == "IMPORT_AND_TAGS") != (self.expected_source_context is not None):
            raise ValueError("source context is required only for IMPORT_AND_TAGS")
        if self.publish_after_scan and not (self.expected_source_context or {}).get("review_sources"):
            raise ValueError("自动发布需要显式选择本次扫描的模型。")
        if self.expected_source_context is not None:
            try:
                validate_source_context(self.expected_source_context)
            except PVIError as exc:
                raise ValueError("invalid source context") from exc
        return self


class Tag(Revision):
    expected_source_context: dict

    @field_validator("expected_source_context")
    @classmethod
    def valid_context(cls, value):
        try:
            return validate_source_context(value)
        except PVIError as exc:
            raise ValueError("invalid source context") from exc


def register_scoped_ingest(app, c, mutate):
    s = c.scopes

    @app.get("/api/ingest/options")
    def options():
        from services.desktop.model_defaults import installed, pixai_activation_option
        installed_pixai = managed_pixai()
        with c.store.read() as tx:
            context, reason, names = None, None, {}
            try:
                context = c.ingest_tagging.context(tx, True)
                names = {
                    m["source_id"]: c.tags.sources.get(tx, m["source_id"])["display_name"]
                    for m in context["members"]
                }
            except PVIError as exc:
                reason = exc.code
            action = None
            if installed_pixai and c.tagging.model_processes:
                action, _ = pixai_activation_option(c, tx, installed_pixai[2])
            return {
                "auto_process_new": c.tag_governance.settings(tx)["auto_process_new"],
                "max_bytes": c.scopes.decode_limits()["max_bytes"],
                "source_context": context,
                "source_names": names,
                "tagging_reason": reason,
                "installed_models_available": bool(c.settings.modules.vision_tagger and installed()),
                "installed_pixai_ready": bool(installed_pixai),
                "installed_pixai_action": action,
                "installed_pixai_projection": c.tags.sources.pointer(tx)["projection_id"] if action else None,
            }

    @app.post("/api/ingest/installed-models")
    def install_local_models(request: Request):
        from services.desktop.model_defaults import activate_installed, register_installed
        replay = c.store.replay(request.method,request.url.path,request.headers.get("idempotency-key",""),request.state.payload)
        if replay:
            return JSONResponse(replay[1],status_code=replay[0])
        identities=register_installed(c)
        return mutate(request,lambda tx:(202,activate_installed(c,tx,identities)))

    @app.post("/api/ingest/installed-pixai")
    def enable_installed_pixai(body: EnablePixai, request: Request):
        from services.desktop.model_defaults import activate_managed_pixai, upgrade_pixai_runtime

        replay = c.store.replay(request.method, request.url.path, request.headers.get("idempotency-key", ""),
                                request.state.payload)
        if replay:
            return JSONResponse(replay[1], status_code=replay[0])
        ready = managed_pixai()
        require(c.settings.modules.vision_tagger and ready and c.tagging.model_processes,
                "MODELS_UNAVAILABLE", "请先完成 PixAI 安装并安全退出后重新打开 PVI。")
        from pvi_core.vision.pixai_devices import effective_policy, selected_device

        effective_policy(c.settings.model_device_policy, selected_device())
        # Registration verifies weights, declared runtime identity and labels.
        # The transaction below rechecks source compatibility before activation.
        manifest = c.taggers.register(ready[0])
        require(manifest["fingerprint"] == ready[2], "MODEL_MANIFEST_CHANGED")
        if body.upgrade_runtime:
            require(not body.replace_legacy, "VALIDATION_ERROR", status=422)
            return mutate(request, lambda tx: (200, upgrade_pixai_runtime(
                c, tx, ready[2], body.expected_projection
            )))
        return mutate(request, lambda tx: (202, activate_managed_pixai(
            c, tx, ready[2], body.expected_projection, body.replace_legacy
        )))

    @app.get("/api/ingest/source-context")
    def source_context():
        with c.store.read() as tx:
            return c.ingest_tagging.context(tx, True)

    @app.post("/api/libraries/{library_id}/browse")
    def browse(library_id: str, body: Browse):
        return s.browse(library_id, body.relative_path, body.cursor, body.limit)

    @app.post("/api/ingest/scan-requests")
    def scan_request(body: ScanRequest, request: Request):
        def action(tx):
            context = body.expected_source_context
            validate_source_context(context)
            require(bool(context.get("review_sources")), "MODEL_SELECTION_REQUIRED", status=422)
            require(c.ingest_tagging.matches(tx, context, True), "SOURCE_CONTEXT_STALE")
            c.scoped_ingest.guard_auto_off(tx)
            receipts = []
            for scope in body.scopes:
                ready = s.prepare(tx, scope.library_id, scope.expected_library_revision, scope.selection,
                                  tag_context=context)
                receipts.append({k: ready[k] for k in ("preparation_id", "job_id", "library_id", "state")})
            return 202, {"requests": receipts}

        return mutate(request, action)

    @app.post("/api/ingest/preparations")
    def prepare(body: Prepare, request: Request):
        return mutate(
            request,
            lambda tx: (202, s.prepare(tx, body.library_id, body.expected_library_revision, body.selection)),
        )

    @app.get("/api/ingest/preparations/{identity}")
    def preparation(identity: str):
        with c.store.read() as tx:
            return s.get(tx, identity)

    @app.get("/api/ingest/preparations/{identity}/items")
    def items(identity: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return s.items(tx, identity, cursor, limit)

    @app.post("/api/ingest/batches/{identity}/pause")
    def pause_scan(identity: str, body: PauseScan, request: Request):
        def action(tx):
            batch = c.scoped_ingest.summary(tx, identity)
            require("review_sources" in (batch.get("source_context") or {}) and batch["tagging_state"] not in {
                "SUCCEEDED", "FAILED", "PARTIAL", "CANCELLED"
            }, "SCAN_NOT_ACTIVE")
            c.jobs.set_scan_paused(tx, identity, body.paused)
            return 200, {"paused": body.paused}
        return mutate(request, action)

    @app.post("/api/ingest/preparations/{identity}/estimate")
    def estimate(identity: str, body: Estimate):
        from pvi_core.kernel.execution_recipes import validate_recipe
        from pvi_core.kernel.ingest_handoff import requested_members

        with c.store.read() as tx:
            ready = s.get(tx, identity)
            require(ready["state"] == "READY", "PREPARATION_NOT_READY")
            manifest = s.manifest(s.preparation(tx, identity))
            hashes = {item["sha256"] for item in manifest["items"]}
            known = {item["sha256"]: item for item in c.assets.tag_snapshot(tx) if item["sha256"] in hashes}
            context = c.ingest_tagging.context(tx, True) | {"review_sources": sorted(body.source_ids)}
            validate_source_context(context)
            excluded = c.ingest_tagging.protection.blocked(
                tx, [{"asset_id": sha, "sha256": sha} for sha in hashes]
            )
            excluded.update(sha for sha, asset in known.items() if asset["hidden"])
            members = []
            for m in requested_members(context):
                fp = m["fingerprint"]
                model = c.taggers.manifest(tx, fp)
                plan = c.tagging.check_admission(model)
                recipe = (
                    validate_recipe(plan["recipes"][plan["selected_device"]], fp)
                    if plan and "recipes" in plan
                    else None
                )
                validate = c.taggers.output_validator(tx, fp)
                reused = 0
                for sha, item in known.items():
                    if sha in excluded:
                        continue
                    cached = c.taggers.cached(tx, sha, fp, recipe)
                    if cached:
                        validate(cached, item)
                        reused += 1
                members.append(
                    {
                        "source_id": m["source_id"],
                        "reusable": reused,
                        "inference": len(hashes - excluded) - reused,
                    }
                )
            return {
                "files": len(manifest["items"]),
                "assets": len(hashes),
                "existing": len(known),
                "new": len(hashes) - len(known),
                "excluded": len(excluded),
                "members": members,
                "context": context,
                "revision": ready["revision"],
                "manifest_hash": ready["manifest_hash"],
            }

    @app.post("/api/ingest/batches/{identity}/publish-preview")
    def publish_preview(identity: str):
        with c.store.read() as tx:
            return c.ingest_tagging.review_publication(tx, identity)

    @app.post("/api/ingest/batches/{identity}/publish")
    def publish(identity: str, body: PublishReview, request: Request):
        return mutate(
            request, lambda tx: (202, c.ingest_tagging.review_publication(tx, identity, body.review))
        )

    @app.post("/api/ingest/preparations/{identity}/cancel")
    def cancel(identity: str, body: Revision, request: Request):
        return mutate(request, lambda tx: (200, s.cancel(tx, identity, body.expected_revision)))

    @app.post("/api/ingest/batches")
    def accept(body: Accept, request: Request):
        replay = c.store.replay(
            request.method,
            request.url.path,
            request.headers.get("idempotency-key", ""),
            request.state.payload,
        )
        if replay:
            return JSONResponse(replay[1], status_code=replay[0])
        if body.mode == "IMPORT_AND_TAGS":
            c.ingest_tagging.preflight(body.expected_source_context)
        validated = c.scoped_ingest.validated(body.preparation_id) if s.enqueue_batch is not None else None

        def action(tx):
            result = s.accept(tx, body.preparation_id, body.expected_revision, body.manifest_hash, validated)
            if body.mode == "IMPORT_AND_TAGS":
                if body.publish_after_scan:
                    require(bool(body.expected_source_context.get("review_sources")), "MODEL_SELECTION_REQUIRED")
                    c.jobs.publish_when_scanned(tx,result["batch_id"])
                intent = c.ingest_tagging.plan(
                    tx, result["batch_id"], body.expected_source_context, "ON_ACCEPT"
                )
                result.update(
                    revision=s.batch(tx, result["batch_id"])["revision"],
                    intent_id=intent["intent_id"],
                    requested_mode=body.mode,
                )
            return 202, result

        return mutate(request, action)

    def page(rows, cursor, limit, keys=None):
        digest = checksum(rows if keys is None else keys)
        offset = 0
        if cursor:
            try:
                old, raw = cursor.split(":")
                offset = int(raw)
                require(old == digest and 0 <= offset <= len(rows), "CURSOR_STALE")
            except ValueError as exc:
                raise PVIError("INVALID_CURSOR", "批次分页游标不合法", 400) from exc
        return {
            "items": rows[offset : offset + limit],
            "next_cursor": f"{digest}:{offset + limit}" if offset + limit < len(rows) else None,
        }

    @app.get("/api/ingest/batches")
    def batches(
        library_id: str | None = None,
        state: str | None = None,
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        with c.store.read() as tx:
            rows = [c.scoped_ingest.summary(tx, b["batch_id"]) for b in s.batch_list(tx, library_id)]
        if state is not None:
            rows = [row for row in rows if row["state"] == state]
        return page(
            rows,
            cursor,
            limit,
            {"library_id": library_id, "state": state, "ids": [r["batch_id"] for r in rows]},
        )

    @app.get("/api/ingest/workstation/batches")
    def workstation_batches():
        with c.store.read() as tx:
            rows = []
            for b in s.batch_list(tx, None):
                intent = s.intent(tx, batch_id=b["batch_id"])
                if intent and "review_sources" in intent["context"]:
                    rows.append(c.scoped_ingest.summary(tx, b["batch_id"]))
            requests = []
            for job in c.jobs.scan_requests(tx):
                requests.append({"job_id": job["job_id"], "library_id": job["library_id"],
                                 "state": job["state"], "error": job["error"]})
        return {"items": rows, "requests": requests}

    @app.get("/api/ingest/batches/{identity}")
    def batch(identity: str):
        with c.store.read() as tx:
            return c.scoped_ingest.summary(tx, identity)

    @app.get("/api/ingest/batches/{identity}/items")
    def batch_items(
        identity: str,
        view: Literal["files", "assets"] = "files",
        state: str | None = None,
        error_code: str | None = None,
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        with c.store.read() as tx:
            b = s.batch(tx, identity)
            prep = s.preparation(tx, b["preparation_id"])
            results = {row["item_id"]: row for row in s.batch_items(tx, identity)}
        frozen = s.manifest(prep)
        rows = [
            {**entry, "state": "UNPROCESSED", **results.get(entry["manifest_item_id"], {})}
            for entry in frozen["items"]
        ]
        if view == "assets":
            ids = sorted({r["asset_id"] for r in rows if r["state"] == "SUCCEEDED"})
            with c.store.read() as tx:
                allowed = c.assets.annotation_availability(tx, ids)
            rows = [
                {"asset_id": aid, "sha256": allowed[aid]["sha256"]}
                for aid in ids
                if allowed.get(aid, {}).get("readable") and not allowed[aid]["hidden"]
            ]
        elif state is not None:
            rows = [r for r in rows if r["state"] == state]
        if view == "files" and error_code is not None:
            rows = [r for r in rows if r.get("error_code") == error_code]
        return page(
            rows,
            cursor,
            limit,
            {"batch_id": identity, "view": view, "state": state, "error_code": error_code, "rows": rows},
        )

    @app.post("/api/ingest/batches/{identity}/cancel")
    def cancel_batch(identity: str, body: Revision, request: Request):
        return mutate(request, lambda tx: (200, c.scoped_ingest.cancel(tx, identity, body.expected_revision)))

    @app.get("/api/ingest/batches/{identity}/results/{result_id}")
    def result(identity: str, result_id: str):
        with c.store.read() as tx:
            s.batch(tx, identity)
            data = s.batch_result(tx, result_id)
            require(data["batch_id"] == identity, "RESULT_NOT_FOUND", status=404)
            return data

    @app.post("/api/ingest/batches/{identity}/retry")
    def retry_batch(identity: str, body: Revision, request: Request):
        replay = c.store.replay(
            request.method,
            request.url.path,
            request.headers.get("idempotency-key", ""),
            request.state.payload,
        )
        if replay:
            return JSONResponse(replay[1], status_code=replay[0])
        with c.store.read() as tx:
            b = s.batch(tx, identity)
        manifest = c.scoped_ingest.validated(b["preparation_id"])
        verified = c.scoped_ingest.verify_returned_files(identity, body.expected_revision, manifest)

        def action(tx):
            current = c.scoped_ingest.summary(tx, identity)
            require(current["revision"] == body.expected_revision, "REVISION_CONFLICT")
            if current["ingest_state"] == "SUCCEEDED" and s.intent(tx, batch_id=identity):
                c.scoped_ingest.restore_verified_files(tx, verified, current["job_id"])
                c.ingest_tagging.retry_tags(tx, identity)
                return 202, c.scoped_ingest.summary(tx, identity)
            return 202, c.scoped_ingest.retry(tx, identity, body.expected_revision)

        return mutate(request, action)

    @app.post("/api/ingest/batches/{identity}/tag")
    def tag_batch(identity: str, body: Tag, request: Request):
        replay = c.store.replay(
            request.method,
            request.url.path,
            request.headers.get("idempotency-key", ""),
            request.state.payload,
        )
        if replay:
            return JSONResponse(replay[1], status_code=replay[0])
        c.ingest_tagging.preflight(body.expected_source_context)

        def action(tx):
            b = s.batch(tx, identity)
            require(b["revision"] == body.expected_revision, "REVISION_CONFLICT")
            require(
                b["state"] in {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"} and b["result_id"],
                "INGEST_NOT_FINISHED",
            )
            previous = s.intent(tx, batch_id=identity)
            require(not c.ingest_tagging.live(tx, previous), "HANDOFF_BUSY")
            c.ingest_tagging.plan(tx, identity, body.expected_source_context, "EXPLICIT")
            return 202, c.scoped_ingest.summary(tx, identity)

        return mutate(request, action)
