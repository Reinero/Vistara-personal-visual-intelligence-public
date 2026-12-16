import asyncio
import hashlib
import hmac
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import Field
from sqlalchemy import text
from starlette.middleware.trustedhost import TrustedHostMiddleware

from pvi_core.jobs.public import SCOPE_RETRY_ERRORS
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.collection_automation import with_options


class LibraryDisplayName(StrictModel):
    expected_name: str = Field(max_length=255)
    display_name: str = Field(min_length=1, max_length=255)


class LibraryCreate(StrictModel):
    root: str = Field(min_length=1)
    display_name: str = Field(min_length=1, max_length=120)


class Scan(StrictModel):
    library_id: str
    force_verify: bool = False


class Revision(StrictModel):
    expected_revision: int = Field(ge=1)


class Resolve(StrictModel):
    method: Literal["POST"]
    path: str = Field(pattern=r"^/api/[a-zA-Z0-9_/-]+$")
    idempotency_key: str = Field(min_length=1, max_length=128)


class PreferenceOption(StrictModel):
    enabled: bool = False
    model_id: str | None = None
    experimental: bool = False


class SearchRequest(StrictModel):
    text: str | None = Field(default=None, max_length=4096)
    asset_id: str | None = None
    top_k: int = Field(default=20, ge=1, le=100)
    library_ids: list[str] = Field(default_factory=list)
    include_hidden: bool = False
    exclude_self: bool = True
    filter_query: str | None = Field(default=None, max_length=4096)
    tag_query: str | None = Field(default=None, max_length=4096)
    query_schema_version: int = Field(default=1, strict=True)
    label_scope: Literal["EFFECTIVE", "CONFIRMED", "PREDICTED"] | None = None
    prediction_scope: dict | None = None
    preference: PreferenceOption = Field(default_factory=PreferenceOption)


class IndexActivate(StrictModel):
    expected_index_revision: int = Field(ge=0)


def public_job(job):
    return {k: v for k, v in job.items() if k not in {"lease_token", "lease_owner", "lease_until", "payload"}}


def create_app(container, token: str, *, request_shutdown=None, external_mcp=None, request_relocation=None):
    from services.desktop.source_identity import loaded_source_identity
    from services.webui.sessions import BrowserSessions

    c = container
    launch_source = loaded_source_identity()
    ui_sessions = BrowserSessions()

    def job_view(job):
        result = public_job(job)
        kind = job["kind"]
        if kind == "workflows.tags.predict":
            with c.store.read() as tx:
                run_id = job["payload"]["run_id"]
                run = c.taggers.run_record(tx, run_id)
                if run["job_id"] == job["job_id"]:
                    device = c.tagging.summary(tx, kind, run).get("device_execution")
                    if device is not None:
                        result["device_execution"] = device
        if kind == "workflows.tags.source_set_build":
            from pvi_core.kernel.tag_types import checked
            with c.store.read() as tx:
                build = c.source_sets.pub.build(tx, job["payload"]["build_id"])
                frozen = checked(build["input_json"], build["checksum"])
                if frozen["build_version"] == "source-publication-v2":
                    result["available_actions"] = {**result["available_actions"], "retry": {"allowed": False, "reason_code": "INIT_REPREPARE_REQUIRED"}}
        if kind == "workflows.retrieval.sealed":
            result["available_actions"] = {
                key: {"allowed": False, "reason_code": "SEALED_PLAN_REQUIRED"} for key in ("retry", "cancel")
            }
            return result
        reason = None
        if kind.startswith(("evaluation.annotation.", "workflows.annotation.")) and not c.annotations.enabled:
            reason = "CAPABILITY_DISABLED"
        elif (
            kind in {"workflows.annotation.rank", "evaluation.annotation.report"} and not c.evaluation.compute
        ):
            reason = "CAPABILITY_DISABLED"
        elif kind == "workflows.annotation.rank" and not c.search.enabled:
            reason = "ENCODER_NOT_READY"
        if reason:
            result["available_actions"] = {
                **result["available_actions"],
                "retry": {"allowed": False, "reason_code": reason},
            }
        return result

    base_origin = f"http://{c.settings.api.host}:{c.settings.api.port}"
    origins = [base_origin, *c.settings.api.origins]
    content_slots = asyncio.Semaphore(2)

    @asynccontextmanager
    async def lifespan(_):
        c.store.check_schema()
        digikam = c.assets.files.digikam_settings
        try:
            if digikam is not None:
                digikam.start_web_decoders()
            yield
        finally:
            if digikam is not None:
                digikam.stop_web_decoders()
            psd_preview.close()
            home_reads.close()

    app = FastAPI(
        title="Vistara-pvi", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.container = c
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
    )

    def error(exc, request_id):
        return JSONResponse(
            {
                "error": {"code": exc.code, "message": exc.message, "details": exc.details},
                "request_id": request_id,
            },
            status_code=exc.status,
        )

    @app.middleware("http")
    async def boundary(request, call_next):
        request.state.request_id = uid()
        if (
            request.url.path.startswith("/api/")
            and request.url.path != "/api/health"
            and request.method != "OPTIONS"
        ):
            auth = request.headers.get("authorization", "")
            if not hmac.compare_digest(auth.encode("utf-8"), f"Bearer {token}".encode("utf-8")):
                return error(
                    PVIError("SESSION_REQUIRED", "Open the local session link from the launcher", 401),
                    request.state.request_id,
                )
            if request.headers.get("origin") and request.headers["origin"] not in origins:
                return error(
                    PVIError("ORIGIN_REJECTED", "Origin is not allowed", 403), request.state.request_id
                )
            if request.method == "POST":
                if request.headers.get("content-type", "").split(";")[0] != "application/json":
                    return error(
                        PVIError("JSON_REQUIRED", "Use application/json", 415), request.state.request_id
                    )
                parts = request.url.path.strip("/").split("/")
                selection_route = request.url.path in {
                    "/api/asset-selections", "/api/people/organize-photos", "/api/people/organize-photos/preview",
                    "/api/people/expand", "/api/people/expand/confirm", "/api/people/newcomers/organize", "/api/people/organize-photos/remove",
                } or (
                    len(parts) == 4
                    and parts[:2] == ["api", "manual-albums"]
                    and bool(parts[2])
                    and parts[3] == "member-selection"
                )
                body_limit = 2 * 1024**2 if selection_route else 64 * 1024
                raw = await request.body()
                if len(raw) > body_limit:
                    return error(
                        PVIError("REQUEST_TOO_LARGE", f"Request body exceeds {body_limit // 1024} KiB", 413),
                        request.state.request_id,
                    )

                def unique(pairs):
                    result = {}
                    for key, value in pairs:
                        if key in result:
                            raise ValueError("Duplicate JSON key")
                        result[key] = value
                    return result

                try:
                    payload = json.loads(
                        raw or b"{}",
                        object_pairs_hook=unique,
                        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Non-finite JSON")),
                    )
                    if not isinstance(payload, dict):
                        raise ValueError("JSON object required")
                    request.state.payload = payload
                except (ValueError, UnicodeDecodeError):
                    return error(
                        PVIError("INVALID_JSON", "Invalid JSON object", 400), request.state.request_id
                    )
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; style-src 'self'; connect-src 'self'; frame-ancestors 'none'"
        )
        return response

    @app.exception_handler(PVIError)
    async def handled(request, exc):
        return error(exc, request.state.request_id)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return error(
            PVIError(
                "VALIDATION_ERROR",
                "Invalid request fields",
                422,
                fields=[{"loc": list(e["loc"]), "message": e["msg"]} for e in exc.errors()],
            ),
            request.state.request_id,
        )

    def mutate(request, action, authorize=None):
        status, result = c.store.mutate(
            request.method,
            request.url.path,
            request.headers.get("idempotency-key", ""),
            request.state.payload,
            action,
            authorize=authorize,
        )
        return JSONResponse(result, status_code=status)

    from pvi_core.kernel.tag_types import require

    @app.get("/api/collections/data-location")
    def data_location():
        root = c.settings.data_dir
        import json
        result_file = root / "runtime/data-relocation.json"
        try:
            result = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = None
        return {"last_relocation": result, "root": str(root), "database": str(root / "db/pvi.sqlite3"),
                "cache": str(root / "thumbnails"), "previews": str(root / "renditions-cache"),
                "staging": str(root / "staging"), "can_relocate": request_relocation is not None}

    @app.get("/api/collections/data-location/footprint")
    def collection_data_footprint():
        from services.desktop.maintenance import data_footprint

        return data_footprint(c.settings.data_dir)

    @app.post("/api/collections/data-location/relocate")
    def relocate_data_location(request: Request):
        def action(tx):
            require(request_relocation is not None, "MAINTENANCE_UNAVAILABLE", "请从 Vistara-pvi 项目入口启动。", 409)
            destination = request.state.payload.get("destination")
            require(isinstance(destination, str) and 0 < len(destination) <= 4096,
                    "MAINTENANCE_TARGET_INVALID", "请输入目标目录。", 422)
            require(not tx.connection.execute(text("SELECT 1 FROM jobs WHERE state='RUNNING' LIMIT 1")).scalar()
                    and (c.jobs.background_paused(tx) or not tx.connection.execute(
                        text("SELECT 1 FROM jobs WHERE state='QUEUED' LIMIT 1")).scalar()),
                    "MAINTENANCE_BUSY", "请先暂停后台处理，等待运行中的任务停下。", 409)
            target = request_relocation(destination)
            return 202, {"destination": str(target)}
        return mutate(request, action)

    from services.api.collection_lifecycle import register_collection_lifecycle
    from services.api.people import register_people

    register_collection_lifecycle(app, c, mutate, token)
    from services.api.collection_tag_operations import register_tag_operations
    register_tag_operations(app,c,mutate)
    from services.api.digikam import register_digikam
    register_digikam(app, c, mutate)

    register_people(app, c, mutate)
    from services.api.people_move import register_people_moves

    register_people_moves(app, c, token)

    from services.api.annotations import register_annotations

    register_annotations(app, c, mutate)
    from services.api.tagging import register_tagging

    register_tagging(app, c, mutate)
    from services.api.scoped_ingest import register_scoped_ingest

    register_scoped_ingest(app, c, mutate)
    from services.api.local_browse import gallery_thumbnail_bytes, register_local_browse

    home_reads = register_local_browse(app, c, mutate)
    from services.api.psd_preview import register_psd_preview

    psd_preview = register_psd_preview(app, c)
    from services.api.backend_readiness import register_backend_readiness

    register_backend_readiness(app, c)
    from services.api.navigation import register_navigation

    register_navigation(app, c, mutate)
    from services.api.fixed_selections import register_fixed_selections

    register_fixed_selections(app, c, mutate)
    from services.api.organization_batches import register_organization_batches

    register_organization_batches(app, c, mutate)
    from services.api.manual_albums import register_manual_albums

    register_manual_albums(app, c, mutate)
    from services.api.tag_governance import register_tag_governance

    register_tag_governance(app, c, mutate)
    from services.api.batch_corrections import register_batch_corrections

    register_batch_corrections(app, c, mutate)
    from services.api.albums import register_albums

    register_albums(app, c, mutate)

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": "0.1.0"}

    from services.api.system_logs import register_system_logs
    register_system_logs(app, c, mutate)

    def stopping():
        return request_shutdown is not None and (c.settings.data_dir / "runtime/stop.request").exists()

    @app.get("/api/runtime/status")
    def runtime_status():
        schema = c.store.schema_version()
        online = c.store.worker_online()
        with c.store.read() as tx:
            return {
                "epoch": c.store.epoch(tx),
                "store_id": c.store.local_user(tx),
                "data_dir": str(c.settings.data_dir),
                "schema": schema,
                "worker_online": online,
                "web_client": "szurubooru",
                "source": launch_source,
                "project_entry": "vistara-source-checkpoints-v1",
                "ui_ticket_version": 1,
                "stopping": stopping(),
                "modules": c.settings.modules.model_dump(),
                "config_digest": hashlib.sha256(c.settings.model_dump_json().encode()).hexdigest(),
                "maintenance_mode": "OFFLINE_DESKTOP",
            }

    @app.get("/api/runtime/activity")
    def runtime_activity():
        with c.store.read() as tx:
            return {"epoch": c.store.epoch(tx), **c.jobs.desktop_activity(tx)}

    if external_mcp is not None:
        @app.get("/api/runtime/external-mcp")
        def external_mcp_status(request: Request):
            if request.headers.get("origin"):
                raise PVIError("MCP_DESKTOP_CONTEXT", "只有本地后台面板可管理 MCP。", 403)
            return external_mcp.status()

        @app.post("/api/runtime/external-mcp")
        def external_mcp_control(request: Request):
            data = request.state.payload
            with c.store.read() as tx:
                epoch = c.store.epoch(tx)
            if (request.headers.get("origin") or not isinstance(data, dict) or
                    data.get("epoch") != epoch or stopping()):
                raise PVIError("MCP_DESKTOP_CONTEXT", "请从当前图库的后台面板重试。", 409)
            action = data.get("action")
            if not isinstance(action, str):
                raise PVIError("MCP_ACTION_INVALID", "未知的 MCP 操作。", 422)
            return external_mcp.control(action)

    @app.post("/api/runtime/ui-ticket", status_code=201)
    def issue_ui_ticket(request: Request):
        # Core authentication runs first. A renderer cannot mint launch tickets.
        with c.store.read() as tx:
            epoch = c.store.epoch(tx)
        if request.headers.get("origin") or request.state.payload != {"epoch": epoch}:
            raise PVIError("UI_TICKET_CONTEXT", "运行实例已变化，请重新打开项目。", 409)
        if stopping():
            raise PVIError("STOP_PENDING", "后台正在安全退出，请等待后重新打开。", 409)
        return {"ticket": ui_sessions.issue(), "epoch": epoch, "expires_in": ui_sessions.TICKET_TTL}

    @app.post("/api/runtime/stop", status_code=202)
    def stop_runtime(request: Request):
        with c.store.read() as tx:
            epoch = c.store.epoch(tx)
        if request_shutdown is None or request.headers.get("origin") or request.state.payload != {"epoch": epoch}:
            raise PVIError("STOP_CONTEXT", "服务已变化，请重新核对后台状态。", 409)
        request_shutdown()
        return {"state": "STOP_REQUESTED"}

    @app.get("/api/openapi.json")
    def openapi():
        return app.openapi()

    @app.get("/api/capabilities")
    def capabilities():
        online = c.store.worker_online()
        with c.store.read() as tx:
            revision = c.store.revision(tx, "capability")
            tag_state = {"current": False, "reason_code": "CAPABILITY_DISABLED"}
            if c.tags.enabled:
                try:
                    tag_state = c.tag_governance.projection_status(tx)
                except PVIError as exc:
                    tag_state = {"current": False, "reason_code": exc.code}

        def capability(available, reason=None, execution=None):
            return {
                "available": available,
                "configured": available,
                "enabled": available,
                "request_available": available,
                "execution_available": available if execution is None else execution,
                "reason_code": reason,
            }

        return {
            "capability_revision": revision,
            "version": "0.1.0",
            "features": {
                "library": capability(True),
                "assets.browse": capability(True),
                "combined_query": capability(True),
                "continuous_browse_v1": capability(True),
                "layered_browse_v1": capability(True),
                "assets.organization": capability(True),
                "assets.fixed_selection": capability(True, None if online else "WORKER_OFFLINE", online),
                "assets.batch_organization": capability(True, None if online else "WORKER_OFFLINE", online),
                "collections.manual_albums": capability(
                    c.settings.modules.collections,
                    "CAPABILITY_DISABLED"
                    if not c.settings.modules.collections
                    else None
                    if online
                    else "WORKER_OFFLINE",
                    c.settings.modules.collections and online,
                ),
                "evaluation.compute": capability(
                    c.settings.modules.evaluation_annotation and c.settings.modules.evaluation_compute
                ),
                "evaluation.annotation": capability(
                    c.settings.modules.evaluation_annotation,
                    None if c.settings.modules.evaluation_annotation else "CAPABILITY_DISABLED",
                ),
                "scan": capability(True, None if online else "WORKER_OFFLINE", online),
                "assets.scope_prepare": capability(True, None if online else "WORKER_OFFLINE", online),
                "assets.scoped_ingest": capability(True, None if online else "WORKER_OFFLINE", online),
                "assets.ingest_tagging": capability(
                    c.tagging.enabled and c.tags.enabled,
                    "CAPABILITY_DISABLED",
                    online and c.tagging.enabled and c.tags.enabled,
                ),
                "assets.scoped_ingest_execution": capability(
                    True, None if online else "WORKER_OFFLINE", online
                ),
                "search.visual": capability(c.search.status()["available"], c.search.status()["reason_code"]),
                "search.tags": {
                    **capability(tag_state["current"], tag_state["reason_code"]),
                    "enabled": c.tags.enabled,
                    "configured": c.tags.enabled,
                },
                "collections": capability(
                    c.collections.enabled, None if c.collections.enabled else "CAPABILITY_DISABLED"
                ),
                "search.hybrid": capability(tag_state["current"], tag_state["reason_code"]),
                "vision.tagger": capability(
                    c.tagging.enabled and c.tags.enabled and c.tagging.runtime_available,
                    None
                    if c.tagging.enabled and c.tags.enabled and c.tagging.runtime_available
                    else "CAPABILITY_DISABLED",
                    c.tagging.enabled and c.tags.enabled and c.tagging.runtime_available and online,
                ),
                "taxonomy.model_sources": capability(
                    c.tags.enabled, None if c.tags.enabled else "CAPABILITY_DISABLED"
                ),
                "taxonomy.multi_source": capability(
                    c.tags.enabled,
                    None if c.tags.enabled else "CAPABILITY_DISABLED",
                    online and c.tags.enabled,
                ),
                "taxonomy.source_corrections": capability(c.tags.enabled, "CAPABILITY_DISABLED"),
                "taxonomy.confirmed_initialization.v1": capability(c.tags.enabled, "CAPABILITY_DISABLED"),
                "query.v3": capability(c.tags.enabled, "CAPABILITY_DISABLED"),
                "taxonomy.predictions": capability(
                    c.tags.enabled, None if c.tags.enabled else "CAPABILITY_DISABLED"
                ),
                "collections.smart_albums": capability(False, "NOT_IMPLEMENTED"),
                "preferences": capability(False, "NOT_IMPLEMENTED"),
            },
            "source_set_format_versions": [1],
            "scoped_ingest_contract_version": 1,
            "fixed_selection_schema_versions": [1, 2],
            "manual_album_schema_versions": [1],
            "manual_album_event_versions": [1, 2],
            "manual_member_batch_schema_versions": [1],
            "organization_batch_schema_versions": [1],
            "max_active_model_sources": 2,
            "correction_event_versions": [1, 2],
            "supported_query_schema_versions": [1, 2, 3],
            "album_definition_versions": [1, 2, 3],
            "network": "disabled",
            "worker_online": online,
            "visual_index": c.search.status(),
            "vision_configured": c.settings.modules.vision,
        }

    @app.get("/api/state/revisions")
    def revisions():
        with c.store.read() as tx:
            return {
                f"{n}_revision": c.store.revision(tx, n)
                for n in ("catalog", "taxonomy", "activation", "capability", "index", "tag_aliases")
            }

    @app.post("/api/operations/resolve")
    def resolve(body: Resolve):
        if not any(
            re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", path), body.path)
            for path, methods in app.openapi()["paths"].items()
            if "post" in methods
        ):
            raise PVIError("UNKNOWN_OPERATION", "Unknown operation path", 400)
        match = re.match(
            r"^/api/evaluation/retrieval-plans/([^/]+)/(?:collection|execution-runs|run)(?:/|$)", body.path
        )
        authorize = (lambda tx: c.sealed_access.authorized(tx, match[1])) if match else None
        if body.path.startswith("/api/tags/"):
            if body.path in {"/api/tags/corrections/v2", "/api/tags/corrections/v2/batch", "/api/tags/corrections/v2/batch/undo", "/api/tags/review-feedback"}:
                receipt = c.store.resolve(body.method, body.path, body.idempotency_key)
                if receipt["state"] == "FOUND" and (
                    body.path.startswith("/api/tags/corrections/v2") or receipt["result"].get("review_context_version") == 2
                ):
                    return receipt

            def authorize(tx):
                c.tags.available()

        if body.path == "/api/albums" or body.path.startswith("/api/albums/"):

            def authorize(tx):
                c.collections.available()

        return c.store.resolve(body.method, body.path, body.idempotency_key, authorize=authorize)

    @app.get("/api/libraries")
    def libraries():
        with c.store.read() as tx:
            return {"items": with_options(tx, c.assets.libraries(tx)), "next_cursor": None}

    @app.post("/api/libraries")
    def register(body: LibraryCreate, request: Request):
        return mutate(request, lambda tx: (201, c.assets.register(tx, body.root, body.display_name)))

    @app.post("/api/libraries/{library_id}/display-name")
    def rename_collection(library_id: str, body: LibraryDisplayName, request: Request):
        name = body.display_name.strip()
        if not name or any(ord(character) < 32 or ord(character) == 127 for character in name):
            raise PVIError("INVALID_DISPLAY_NAME", "请输入有效的合集显示名。", 422)

        def write(tx):
            library = c.assets.library(tx, library_id)
            if library["retired_at"] is not None:
                raise PVIError("LIBRARY_RETIRED", "合集登记已退役。", 409)
            if library["display_name"] != body.expected_name:
                raise PVIError("DISPLAY_NAME_CHANGED", "合集显示名已变化，请刷新后重试。", 409)
            if library["display_name"] != name:
                tx.connection.execute(text(
                    "UPDATE libraries SET display_name=:name WHERE library_id=:id"
                ), {"name": name, "id": library_id})
                c.store.audit(tx, "libraries.rename", library_id, {"display_name": name})
            return 200, {"library_id": library_id, "display_name": name}

        return mutate(request, write)

    @app.post("/api/collections/local")
    def add_local_collection(body: LibraryCreate, request: Request):
        def register_and_scan(tx):
            c.tag_governance.manual_scan_only(tx)
            root = c.assets.validate_root(body.root)
            old = next((l for l in c.assets.libraries(tx) if Path(l["root"]) == root and not l["enabled"]), None)
            library = (c.workflows.set_enabled(tx, old["library_id"], True, old["revision"])
                       if old else c.assets.register(tx, body.root, body.display_name))
            job = c.workflows.queue(tx, library["library_id"], catalog_only=True)
            return 202, dict(library, job_id=job["job_id"])
        return mutate(request, register_and_scan)

    @app.get("/api/collections/progress")
    def collection_progress():
        with c.store.read() as tx:
            active = c.jobs.active_kind(tx, "workflows.library_ingest") + c.jobs.active_kind(tx, "workflows.scoped_ingest")
            return {"background_paused": c.jobs.background_paused(tx),
                    "items": [{"id": j["job_id"], "name": c.assets.library(tx,j["library_id"])["display_name"],
                               "state": j["state"], "checkpoint": j["checkpoint"]} for j in active]}

    @app.post("/api/libraries/scan")
    def scan(body: Scan, request: Request):
        def action(tx):
            job = c.workflows.queue(tx, body.library_id, body.force_verify)
            return 202, {
                "job_id": job["job_id"],
                "state": job["state"],
                "status_url": f"/api/jobs/{job['job_id']}",
            }

        return mutate(request, action)

    @app.post("/api/libraries/{library_id}/disable")
    def disable(library_id: str, body: Revision, request: Request):
        return mutate(
            request, lambda tx: (200, c.workflows.set_enabled(tx, library_id, False, body.expected_revision))
        )

    @app.post("/api/libraries/{library_id}/enable")
    def enable(library_id: str, body: Revision, request: Request):
        return mutate(
            request, lambda tx: (200, c.workflows.set_enabled(tx, library_id, True, body.expected_revision))
        )

    @app.get("/api/assets")
    def assets(
        library_ids: list[str] = Query(default=[]),
        include_hidden: bool = False,
        sort: Literal["imported_desc", "imported_asc"] = "imported_desc",
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        filter_query: str | None = None,
        query_schema_version: int = 1,
        label_scope: str | None = None,
        prediction_scope: str | None = None,
        expected_taxonomy_revision: int | None = None,
        expected_catalog_revision: int | None = None,
    ):
        c.tag_governance.mode(query_schema_version, label_scope)
        try:
            prediction = json.loads(prediction_scope) if prediction_scope is not None else None
        except ValueError as exc:
            raise PVIError("QUERY_SCOPE_INVALID", "模型范围JSON无效", 422) from exc
        with c.store.read() as tx:
            c.tag_projection.resolve_scope(
                tx,
                query_schema_version,
                c.tag_governance.mode(query_schema_version, label_scope),
                prediction,
                False,
            )
        if filter_query:
            with c.store.read() as tx:
                result = c.tag_projection.query(
                    tx,
                    filter_query,
                    {"library_ids": library_ids, "include_hidden": include_hidden, "sort": sort},
                    query_schema_version,
                    label_scope,
                    cursor,
                    limit,
                    expected_taxonomy_revision,
                    expected_catalog_revision,
                    prediction_scope=prediction,
                )
            c.evaluation_workflows.record_development_searches([filter_query, result["canonical_text"]])
            with c.store.read() as current_tx:
                c.tag_projection.verify_result(current_tx, result)
            return result
        with c.store.read() as tx:
            return c.assets.list_assets(tx, library_ids, include_hidden, sort, cursor, limit)

    @app.get("/api/assets/{asset_id}")
    def detail(asset_id: str):
        from pvi_core.assets.adapters.digikam_ratings import source_ratings

        with c.store.read() as tx:
            result = c.assets.detail(tx, asset_id)
            result["digikam_ratings"] = source_ratings(tx, asset_id)
        result.pop("thumbnail_ref", None)
        return result

    @app.get("/api/assets/{asset_id}/thumbnail")
    def thumbnail(asset_id: str):
        raw = c.assets.thumbnail(asset_id)
        if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
            # The public thumbnail API promises PNG to existing CLI/MCP consumers.
            import io

            from PIL import Image

            with Image.open(io.BytesIO(raw)) as image:
                output = io.BytesIO()
                image.save(output, format="PNG", compress_level=1)
                raw = output.getvalue()
        return Response(raw, media_type="image/png")

    @app.get("/api/assets/{asset_id}/content")
    async def content(asset_id: str):
        async with content_slots:
            from starlette.concurrency import run_in_threadpool

            data, mime = await run_in_threadpool(c.assets.original, asset_id)
            return Response(data, media_type=mime)

    @app.get("/api/indexes")
    def indexes():
        with c.store.read() as tx:
            rows = c.search.indexes.list(tx)
            active = c.store.active(tx)
        return {
            "items": [
                {k: v for k, v in row.items() if k not in {"model_path", "manifest_ref"}} for row in rows
            ],
            "next_cursor": None,
            "active": active,
        }

    @app.post("/api/indexes/rebuild")
    def rebuild(request: Request):
        if not c.indexing:
            raise PVIError("ENCODER_NOT_READY", "Configure a local experimental encoder first", 503)
        if request.state.payload:
            raise PVIError(
                "VALIDATION_ERROR", "Rebuild uses the configured desired encoder; body must be empty", 422
            )
        return mutate(request, lambda tx: (202, job_view(c.indexing.queue(tx))))

    @app.post("/api/indexes/{generation_id}/activate")
    def activate_index(generation_id: str, body: IndexActivate, request: Request):
        replay = c.store.replay(
            "POST", request.url.path, request.headers.get("idempotency-key", ""), request.state.payload
        )
        if replay:
            return JSONResponse(replay[1], status_code=replay[0])
        c.search.prepare_activation(generation_id)
        return mutate(
            request, lambda tx: (200, c.store.activate(tx, generation_id, body.expected_index_revision))
        )

    @app.post("/api/search/{mode}")
    def search(mode: str, body: SearchRequest):
        if mode not in {"visual", "similar", "tags", "hybrid"}:
            raise PVIError("NOT_FOUND", "Unknown search mode", 404)
        if body.tag_query and mode != "hybrid":
            raise PVIError("VALIDATION_ERROR", "软标签召回仅用于混合检索", 422)
        if mode == "hybrid" or body.filter_query or body.tag_query:
            require_mode = (
                mode == "hybrid"
                or (mode == "visual" and body.text and not body.asset_id)
                or (mode == "similar" and body.asset_id and not body.text)
            )
            if not require_mode:
                raise PVIError("VALIDATION_ERROR", "搜索输入与模式不一致", 422)
            result = c.hybrid.query(mode, body.model_dump())
            if body.preference.enabled:
                result["warnings"].append("PREFERENCE_UNAVAILABLE")
            return result
        if mode == "visual" and (not body.text or not body.text.strip() or body.asset_id):
            raise PVIError("VALIDATION_ERROR", "Visual search requires text and no asset_id", 422)
        if mode == "similar" and (not body.asset_id or body.text):
            raise PVIError("VALIDATION_ERROR", "Similar search requires asset_id and no text", 422)
        if body.text:
            c.evaluation_workflows.record_development_search(body.text)
        result = c.search.query(
            body.text, body.asset_id, body.top_k, body.library_ids, body.include_hidden, body.exclude_self
        )
        if body.preference.enabled:
            result["warnings"].append("PREFERENCE_UNAVAILABLE")
        return result

    @app.get("/api/jobs")
    def jobs(cursor: str | None = None, limit: int = Query(default=50, ge=1, le=200)):
        with c.store.read() as tx:
            result = c.jobs.list(tx, cursor, limit)
        result["items"] = [job_view(j) for j in result["items"]]
        return result

    @app.get("/api/jobs/{job_id}")
    def job_detail(job_id: str):
        with c.store.read() as tx:
            return job_view(c.jobs.get(tx, job_id))

    @app.get("/api/jobs/{job_id}/items")
    def items(
        job_id: str,
        cursor: str = "",
        limit: int = Query(default=50, ge=1, le=200),
        state: list[Literal["FAILED", "SKIPPED", "SUCCEEDED"]] = Query(default=[]),
    ):
        with c.store.read() as tx:
            return c.jobs.items(tx, job_id, cursor, limit, state)

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: str, request: Request):
        with c.store.read() as tx:
            if c.jobs.get(tx, job_id)["kind"] in {
                "collections.manual_members",
                "assets.member_selection_prepare",
            }:
                raise PVIError("MANUAL_CONTROL_REQUIRED", "请在原相册/成员批次中控制", 409)
            if c.jobs.get(tx, job_id)["kind"] == "assets.organization_batch":
                raise PVIError("BATCH_CONTROL_REQUIRED", "请在原批次内控制任务", 409)
            if c.jobs.get(tx, job_id)["kind"] == "assets.selection_prepare":
                raise PVIError("SELECTION_CONTROL_REQUIRED", "请在固定选择内取消", 409)
            if c.jobs.get(tx, job_id)["kind"] == "workflows.retrieval.sealed":
                raise PVIError("SEALED_PLAN_REQUIRED", "请在原封存计划内取消", 409)
        return mutate(request, lambda tx: (200, job_view(c.jobs.cancel(tx, job_id))))

    @app.post("/api/jobs/{job_id}/retry")
    def retry(job_id: str, request: Request):
        def action(tx):
            previous = c.jobs.get(tx, job_id)
            if previous["kind"] == "workflows.tags.collection_complete":
                raise PVIError("MANUAL_CONTROL_REQUIRED","请从合集补扫回执重新审核或重新受理",409)
            epoch = request.state.payload.get("desktop_epoch")
            if "desktop_epoch" in request.state.payload:
                if not epoch or request.headers.get("origin") or epoch != c.store.epoch(tx) or stopping():
                    raise PVIError("RETRY_CONTEXT", "后台服务已变化，请刷新任务后重试。", 409)
                allowed = c.jobs.desktop_activity(tx)["retryable"]
                if not any(row["job_id"] == job_id and not row["operation"] for row in allowed):
                    raise PVIError("JOB_NOT_RETRYABLE", "任务已变化，请刷新。", 409)
            if previous["kind"] in {"collections.manual_members", "assets.member_selection_prepare"}:
                raise PVIError("MANUAL_CONTROL_REQUIRED", "请在原相册/成员批次中控制", 409)
            if previous["kind"] == "assets.selection_prepare":
                raise PVIError("NEW_SELECTION_REQUIRED", "请刷新原查询后创建新选择", 409)
            scope_error = SCOPE_RETRY_ERRORS.get(previous["kind"])
            if scope_error:
                raise PVIError(*scope_error, 409)
            if previous["kind"] == "workflows.retrieval.sealed":
                raise PVIError("SEALED_PLAN_REQUIRED", "请在原封存计划内恢复", 409)
            if not previous["available_actions"]["retry"]["allowed"]:
                raise PVIError(
                    "JOB_NOT_RETRYABLE", "Only failed, partial or cancelled tasks can be retried", 409
                )
            if previous["kind"] == "people.scan":
                new = c.jobs.submit_people(tx, previous["payload"])
            elif previous["kind"] == "assets.rendition_prepare":
                new = c.renditions.retry(tx, previous)
            elif previous["kind"] == "workflows.tags.source_set_build":
                new = c.source_sets.retry(tx, previous)
            elif previous["kind"] == "workflows.tags.project":
                new = c.tag_projection.retry(tx, previous)
            elif previous["kind"] in {"workflows.tags.predict", "workflows.tags.legacy_import"}:
                new = c.tagging.retry(tx, previous)
            elif previous["kind"] == "workflows.rebuild_visual":
                if not c.indexing:
                    raise PVIError("ENCODER_NOT_READY", "Vision disabled", 503)
                new = c.indexing.queue(tx)
            elif previous["kind"] == "evaluation.annotation.prepare":
                pid = previous["payload"]["project_id"]
                p = c.annotations.project(tx, pid)
                result = c.annotations.transition(
                    tx, pid, "retry-prepare", {"expected_revision": p["revision"]}
                )
                new = c.jobs.get(tx, result["job_id"])
            elif previous["kind"] in {
                "evaluation.annotation.candidates",
                "workflows.annotation.rank",
                "evaluation.annotation.report",
            }:
                new = c.evaluation_workflows.retry(tx, previous)
            else:
                new = c.workflows.queue(
                    tx, previous["library_id"], True, job_id,
                    catalog_only=previous["payload"].get("catalog_only", False),
                )
            return 202, {"job_id": new["job_id"], "state": new["state"], "retry_of": job_id}

        return mutate(request, action)

    from services.api.source_sets import register_source_sets

    register_source_sets(app, c, mutate)

    @app.get("/api/{path:path}")
    def unknown_api(path: str):
        raise PVIError("NOT_FOUND", "API endpoint not implemented", 404)

    from services.webui.delivery import DesktopFrontend

    app.add_middleware(
        DesktopFrontend, port=c.settings.api.port, token=token, sessions=ui_sessions, request_shutdown=request_shutdown,
        read_detail=detail, navigation=app.state.browse_navigation,
        read_thumbnail=lambda asset_id: gallery_thumbnail_bytes(c.assets, asset_id),
        gif_playback=app.state.browse_navigation.gif_playback,
    )
    app.state.ui_sessions = ui_sessions
    return app
