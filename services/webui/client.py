"""Szurubooru desktop client and its session-scoped PVI adapter."""

import asyncio
import hashlib
import http.client
import json
import re
import secrets
from concurrent.futures import Future
from pathlib import Path
from threading import Lock, local
from time import monotonic, perf_counter
from typing import Literal
from unicodedata import normalize
from urllib.parse import quote, unquote, urlencode, urlsplit
from uuid import UUID

from starlette.concurrency import run_in_threadpool

from fastapi import FastAPI, Query
from fastapi import Request as BrowserRequest
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from pvi_core.assets.query_types import BrowseFolder, BrowseSortKey, CatalogClause, GalleryGroup
from pvi_core.assets.raster import MIME, RasterFormat
from pvi_core.kernel.browse_timing import capture, elapsed, measure
from pvi_core.kernel.navigation import MAX_CATALOG_OFFSET
from pvi_core.kernel.types import PVIError

PAGE_SIZE = 42
PEOPLE_MATCH_LIMIT = 512


class PeopleMatch(BaseModel, extra="forbid"):
    state: dict
    assets: list[UUID] = Field(max_length=PEOPLE_MATCH_LIMIT)
COOKIE = "pvi_szuru_m0"


def detail_around(result):
    return {**result, **{key: {"id": result[key]} if result[key] else None for key in ("prev", "next")}}
MODEL_KEYS = {"SmilingWolf-wd-swinv2-tagger-v3": "wd", "pixai-tagger-v1.0": "pixai"}
Source = Literal["any", "wd", "pixai", "all"]
PostSort = Literal["name_asc", "name_desc", "imported_desc", "imported_asc", "tags"]
IDENTITY_FIELDS = (
    "store_id",
    "catalog_revision",
    "capability_revision",
    "projection_version",
    "source_set_id",
    "tag_aliases_revision",
)


class PreviewError(Exception):
    def __init__(self, status, message, code=None, details=None):
        self.status = status
        self.message = message
        self.code = code
        self.details = details


class TagTerm(BaseModel, extra="forbid"):
    value: str = Field(min_length=1, max_length=128)
    field: Literal["tag", "canonical", "raw_tag"] = "tag"
    group: Literal["include", "refine", "exclude"] = "include"


class HomeTerm(TagTerm):
    field: Literal["tag", "canonical", "raw_tag", "folder", "name", "date", "score", "favorite", "tagged",
                   "orientation", "digikam", "digikam_rating"] = (
        "tag"
    )
    start: str | None = None
    before: str | None = None
    label: str | None = Field(default=None, max_length=1024)


class FeedbackChange(BaseModel, extra="forbid"):
    expected_revision: int = Field(ge=0, strict=True)
    rating: int | None = Field(default=None, ge=1, le=5, strict=True)
    favorite: bool | None = Field(default=None, strict=True)
    inherit_rating: bool = Field(default=False, strict=True)


class HomeState(BaseModel, extra="forbid"):
    sort_keys: list[BrowseSortKey] | None = Field(default=None, max_length=3)
    group_by: GalleryGroup = "none"
    order: Literal[
        "name_asc",
        "name_desc",
        "path_asc",
        "path_desc",
        "created_asc",
        "created_desc",
        "modified_asc",
        "modified_desc",
        "bytes_asc",
        "bytes_desc",
        "format_asc",
        "format_desc",
        "rating_asc",
        "rating_desc",
        "area_asc",
        "area_desc",
        "orientation_asc",
        "orientation_desc",
        "imported_asc",
        "imported_desc",
        "tags",
    ] = "imported_desc"
    tab: Literal["folders", "tags", "dates", "mine"] = "folders"
    browse_version: str | None = Field(default=None, max_length=160)
    presence: Literal["", "has_tags", "no_tags"] = ""
    file_format: Literal[""] | RasterFormat = ""
    people_group: str | None = None
    people_version: str | None = None
    min_width: int | None = Field(default=None, ge=0)
    min_bytes: int | None = Field(default=None, ge=0)
    library: str | None = None
    directory: str | None = Field(default=None, max_length=1024)
    folder_scopes: list[BrowseFolder] = Field(default_factory=list, max_length=50)
    folder_scope_empty: bool = Field(default=False, strict=True)
    recursive: bool = True
    source: Source = "any"
    terms: str = ""
    mode: Literal["AND", "OR"] = "AND"
    start: str | None = None
    before: str | None = None
    unknown: bool = False
    view: Literal["favorites", "rated", "history"] = "favorites"
    sort: Literal["recent", "highest", "lowest"] = "recent"
    rating: int | None = Field(default=None, ge=1, le=5)
    history_start: str | None = None
    history_before: str | None = None
    personal_album: UUID | None = None
    offset: int = Field(default=0, ge=0, le=MAX_CATALOG_OFFSET)


def home_state(serialized):
    try:
        state = HomeState.model_validate_json(serialized) if serialized else HomeState()
    except ValidationError:
        raise PreviewError(422, "图库导航条件无效。") from None
    keys = state.sort_keys or []
    if len({key.rsplit("_", 1)[0] for key in keys}) != len(keys):
        raise PreviewError(422, "排序条件不能重复。")
    if state.offset % PAGE_SIZE:
        raise PreviewError(422, "图库分页位置无效。")
    return state


TERMS = TypeAdapter(list[TagTerm])
HOME_TERMS = TypeAdapter(list[HomeTerm])


def parse_terms(query, terms):
    try:
        result = (
            TERMS.validate_json(terms) if terms else [TagTerm(value=query.strip())] if query.strip() else []
        )
    except ValidationError:
        raise PreviewError(422, "标签条件无效。") from None
    if len(result) > 12 or any(any(ord(char) < 32 for char in term.value) for term in result):
        raise PreviewError(422, "最多十二项标签条件，标签中不可含控制字符。")
    return result


def expression(terms, mode, resolve):
    groups = {"include": [], "refine": [], "exclude": []}
    for term in terms:
        value = normalize("NFC", term.value.strip())
        if not value:
            raise PreviewError(422, "标签不能为空。")
        field, value = resolve(value) if term.field == "tag" else (term.field, value)
        groups[term.group].append(f"{field}:{json.dumps(value, ensure_ascii=False)}")
    parts = groups["include"]
    if len(parts) > 1:
        parts = ["(" + f" {mode} ".join(parts) + ")"]
    return " AND ".join([*parts, *groups["refine"], *(f"NOT {item}" for item in groups["exclude"])])


class PVI:
    def __init__(self, address, token):
        self.authority = urlsplit(address).netloc
        self.token = token
        self.connections = local()

    def _connection(self, timeout):
        cached = getattr(self.connections, "connection", None)
        if cached is not None and monotonic() - self.connections.used < 4:
            cached.timeout = timeout
            if cached.sock is not None:
                cached.sock.settimeout(timeout)
            return cached
        if cached is not None:
            cached.close()
        connection = http.client.HTTPConnection(self.authority, timeout=timeout)
        self.connections.connection = connection
        self.connections.used = monotonic()
        return connection

    def read(self, path, body=None, *, image=False, operation=None, timeout=30, timed=False):
        headers = {"Authorization": f"Bearer {self.token}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if operation is not None:
            headers["Idempotency-Key"] = operation
        data = json.dumps(body).encode() if body is not None else None
        method = "GET" if body is None else "POST"
        for attempt in range(2):
            connection = self._connection(timeout)
            try:
                connection.request(method, path, body=data, headers=headers)
                with connection.getresponse() as reply:
                    status, mime, raw = reply.status, reply.headers.get_content_type(), reply.read()
                    timing = reply.getheader("Server-Timing", "") if timed else ""
            except TimeoutError:
                connection.close()
                self.connections.connection = None
                raise PreviewError(504, "请求超时，请稍后重试。", "MEDIA_TIMEOUT") from None
            except (OSError, http.client.HTTPException) as error:
                connection.close()
                self.connections.connection = None
                if attempt == 0 and method == "GET" and isinstance(error, http.client.RemoteDisconnected):
                    continue
                raise PreviewError(503, "Vistara-pvi 服务暂不可用，请检查桌面运行状态。") from None
            self.connections.used = monotonic()
            break
        if 200 <= status < 300:
            if timed and image and status == 202:
                return None, None, ""
            if timed and image:
                return raw, mime, timing
            return (raw, mime) if image else json.loads(raw)
        message, code, details = "Vistara-pvi 无法读取该结果。", None, None
        try:
            value = json.loads(raw).get("error", {})
            message = value.get("message") or message
            code = value.get("code")
            if code == "NEWCOMERS_CHANGED":
                details = value.get("details")
        except (ValueError, AttributeError):
            pass
        if status == 409:
            if code == "QUERY_CONTEXT_CHANGED":
                message = "图库或已发布标签正在更新，稍后可重试当前操作。"
            elif code == "CURSOR_STALE":
                message = "当前列表已更新，请刷新列表。"
            elif code == "NAVIGATION_STALE":
                message = "当前图片或浏览范围已更新，请重新打开图片。"
        raise PreviewError(status, message, code, details)


def preview_binding(file):
    # Public identities only. This is a client-side invalidation hint, never a ticket.
    return f"{file['file_id']}:{file.get('file_revision', file.get('revision'))}"


def post_record(asset, file_size=None):
    aid = asset["asset_id"]
    post = {
        "id": aid,
        "type": "image",
        "thumbnailUrl": f"/media/{aid}/thumbnail",
        "displayName": asset["display_name"],
        "format": asset.get("format"),
        "width": asset.get("width"),
        "height": asset.get("height"),
    }
    if "group_key" in asset:
        post.update(groupKey=asset["group_key"], groupLabel=asset["group_label"])
    if file_size is not None:
        post.update(
            contentUrl=f"/media/{aid}/original",
            canvasWidth=asset["width"],
            canvasHeight=asset["height"],
            mimeType=MIME[asset["format"]],
            fileSize=file_size,
            creationTime=asset["imported_at"],
            displayName=asset["display_name"],
            digikamRatings=asset.get("digikam_ratings", []),
        )
    return post


def query_identity(page, rule):
    revisions = {field: page.get(field) for field in IDENTITY_FIELDS}
    if rule["filters"].get("sort", "").startswith("rating_") or any(
        clause["field"] in {"score", "favorite"} for clause in rule["filters"].get("catalog_clauses", [])
    ):
        revisions["asset_user_revision"] = page.get("asset_user_revision")
    basis = [rule, revisions]
    return hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()


class GifPlaybackResponse(Response):
    """Own the verified disk snapshot until delivery finishes or the client disconnects."""
    def __init__(self, snapshot):
        super().__init__()
        self.snapshot = snapshot

    async def __call__(self, scope, receive, send):
        try:
            path = await run_in_threadpool(self.snapshot.__enter__)
        except PVIError as exc:
            raise PreviewError(exc.status, exc.message, exc.code) from exc
        try:
            response = FileResponse(path, media_type="image/gif", headers={"Cache-Control": "no-store"})
            response.chunk_size = 1024 * 1024
            await response(scope, receive, send)
        finally:
            self.snapshot.__exit__(None, None, None)


def create_client(pvi, dist, port, *, sessions=None, request_shutdown=None, read_thumbnail=None, gif_playback=None, read_detail=None, navigation=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    session = secrets.token_urlsafe(32)
    def valid_cookie(request):
        value = request.cookies.get(cookie, "")
        return sessions.valid(value) if sessions is not None else secrets.compare_digest(value, session)

    cookie = COOKIE if port == 48682 else f"{COOKIE}_{port}"
    host = f"127.0.0.1:{port}"
    def libraries():
        data = pvi.read("/api/libraries")
        return {row["library_id"]: row["display_name"] for row in data["items"] if row["enabled"]}

    def catalog_filters():
        ids = list(libraries())
        return {"library_ids": ids if len(ids) <= 50 else [], "sort": "imported_desc"}

    from services.webui.workstation import register_workstation
    register_workstation(app, pvi, host, PreviewError)
    capacity = asyncio.Semaphore(12)

    def models():
        data = pvi.read("/api/tags/predictors?limit=200")
        return [{"key": MODEL_KEYS.get(row["tagger_id"], row["tagger_id"]), **row} for row in data["items"]]

    publication_lock = Lock()
    publication_read = None

    def active_models():
        nonlocal publication_read
        with publication_lock:
            leader = publication_read is None
            if leader:
                publication_read = Future()
            pending = publication_read
        if leader:
            try:
                state = pvi.read("/api/tags/source-set-state")
            except Exception as error:
                pending.set_exception(error)
            else:
                pending.set_result(state)
            finally:
                with publication_lock:
                    publication_read = None
        state = pending.result()
        if state.get("reason_code") == "TAG_PROJECTION_VALIDATING":
            raise PreviewError(503, "正在核验已发布标签，请稍后重试。", "TAG_PROJECTION_VALIDATING")
        if state.get("projection_id") and state.get("reason_code") == "TAG_PROJECTION_PENDING":
            raise PreviewError(503, "已保存的模型标签正在等待搜索索引更新。", "TAG_PROJECTION_PENDING")
        if not state["valid"] or not state["read_members"]:
            raise PreviewError(409, "当前没有可用的活动发布。")
        active = [{"key": MODEL_KEYS.get(row["tagger_id"], row["tagger_id"]), **row}
                  for row in state["read_members"]]
        return state["projection_id"], state["active_source_set_id"], active

    def fixed_scope(source, active):
        matches = [model["source_id"] for model in active if model["key"] == source]
        if source not in {"any", "all"} and len(matches) != 1:
            raise PreviewError(409, "所选模型没有唯一的活动发布。")
        return matches[0] if matches else source

    def resolve(value, active):
        match = pvi.read("/api/tags/resolve-name?" + urlencode({"alias": value}))
        if match["status"] == "AMBIGUOUS":
            names = "、".join(item["concept"]["slug"] for item in match["matches"])
            raise PreviewError(422, f"「{value}」有歧义，请选择具体原词：{names}。")
        if match["status"] in {"RESOLVED", "RAW_RESOLVED"}:
            return "tag", value
        targets = set()
        for model in active:
            result = pvi.read(
                f"/api/tags/predictors/{model['fingerprint']}/catalogue?"
                + urlencode({"q": value, "exact": "true", "match_names": "true", "limit": 200})
            )
            targets.update(row["raw_tag"] for row in result["items"])
        literal = sorted(raw for raw in targets if raw.casefold() == value.casefold())
        if len(literal) == 1:
            return "raw_tag", literal[0]
        if len(targets) == 1:
            return "raw_tag", targets.pop()
        if targets:
            raise PreviewError(422, f"「{value}」对应多个原词，请选择：" + "、".join(sorted(targets)))
        raise PreviewError(422, f"没有登记标签「{value}」。请修改输入或查词表。")

    def search_rule(query, source, terms, mode, browse_filters=None, tag_status=None):
        conditions = parse_terms(query, terms)
        uses_sources = bool(conditions or tag_status in {'ready','not_ready'} or (tag_status and source in {'wd','pixai'}))
        named = any(term.field == "tag" for term in conditions)
        fixed_source = uses_sources and source not in {"any", "all"}
        active = active_models()[2] if named or fixed_source else []
        fixed = fixed_scope(source, active) if fixed_source else source
        source_ids = [fixed] if uses_sources and source not in {"any", "all"} else []
        lookup_models = [m for m in active if not source_ids or m["source_id"] in source_ids]
        filter_query = expression(conditions, mode, lambda value: resolve(value, lookup_models))
        return {
            "filters": browse_filters if browse_filters is not None else catalog_filters(),
            "filter_query": filter_query,
            "label_scope": "PREDICTED" if source == "all" else "EFFECTIVE",
            "query_schema_version": 3,
            **({"tag_status": tag_status} if tag_status else {}),
            "prediction_scope": {
                "selection": "FIXED_SOURCES" if source_ids else "ALL_ACTIVE",
                "source_ids": source_ids,
                "support": "ALL" if source == "all" else "ANY",
            },
        }

    def read_page(rule, snapshot, offset=0, *, clamp=False):
        if not 0 <= offset <= MAX_CATALOG_OFFSET or offset % PAGE_SIZE:
            raise PreviewError(422, "分页位置无效。")
        page = pvi.read("/api/browse/query", {**rule, "limit": PAGE_SIZE, "page_offset": offset})
        identity = query_identity(page, rule)
        if snapshot and snapshot != identity:
            raise PreviewError(409, "查询快照已变化，请从第一页重新搜索。")
        if not clamp and page["page_offset"] != offset:
            raise PreviewError(404, "该页已不存在。")
        return page, identity

    def asset(aid):
        # Authenticated same-process desktop requests can use the identical
        # asset reader without another loopback request and JSON round trip.
        try:
            result = read_detail(str(aid)) if read_detail else pvi.read(f"/api/assets/{aid}")
        except PVIError as exc:
            raise PreviewError(exc.status, exc.message, exc.code) from exc
        files = [file for file in result["files"] if file["enabled"] and file["status"] == "AVAILABLE"]
        if result["hidden"] or not files:
            raise PreviewError(404, "图像不在当前图库。")
        return result, files[0]

    def error_response(status, message, code=None, details=None):
        body = {"name": "PviPreviewError", "description": message}
        if (
            status == 409 and code in {"QUERY_CONTEXT_CHANGED", "CURSOR_STALE", "HOME_VIEW_STALE",
                                       "NAVIGATION_SCOPE_CHANGED", "NAVIGATION_STALE"}
            or status == 503 and code == "TAG_PROJECTION_VALIDATING"
            or status == 404 and code == "NAVIGATION_FILE_UNAVAILABLE"
            or code in {"MEDIA_BUSY", "MEDIA_TIMEOUT", "RASTER_DECODE_TIMEOUT", "ASSET_FILE_MISSING",
                        "ASSET_CONTENT_CHANGED", "IMAGE_DECODE_FAILED", "MEDIA_DESCRIPTION_INVALID"}
        ):
            body["code"] = code
        if details:
            body["details"] = details
        return JSONResponse(body, status_code=status)

    @app.exception_handler(PreviewError)
    async def preview_error(_request, exc):
        return error_response(exc.status, exc.message, exc.code, exc.details)

    @app.middleware("http")
    async def browser_session(request: BrowserRequest, call_next):
        if request.headers.get("host") != host:
            return error_response(403, "请使用 Vistara-pvi 的本机地址。")
        site = request.headers.get("sec-fetch-site", "none")
        protected = request.url.path.startswith(("/api/", "/media/"))
        if protected and (
            site not in {"none", "same-origin"}
            or not valid_cookie(request)
        ):
            return error_response(401, "会话无效，请重新打开项目。")
        if protected and request.url.path.startswith(("/api/post/", "/media/")):
            with capture() as timing:
                started = perf_counter()
                async with capacity:
                    elapsed("admission", started)
                    request.state.admitted = perf_counter()
                    response = await call_next(request)
                    elapsed("service", request.state.admitted)
                values = [f"{k};dur={v:.2f}" for k, v in timing.items()]
                if response.headers.get("Server-Timing"):
                    values.insert(0, response.headers["Server-Timing"])
                response.headers["Server-Timing"] = ", ".join(values)
        elif protected:
            async with capacity:
                if request.method == "GET" and request.url.path in {
                    "/api/pvi/library-items", "/api/pvi/home-view", "/api/pvi/people", "/api/pvi/people-ordered",
                } and await request.is_disconnected():
                    response = Response(status_code=499)
                else:
                    response = await call_next(request)
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
        )
        if (
            sessions is None
            and response.headers.get("content-type", "").startswith("text/html")
            and response.status_code == 200
            and site in {"none", "same-origin"}
            and request.headers.get("sec-fetch-mode") == "navigate"
            and request.headers.get("sec-fetch-dest") == "document"
        ):
            response.set_cookie(cookie, session, httponly=True, samesite="strict")
        return response

    @app.post("/api/pvi/shutdown", status_code=202)
    def shutdown(request: BrowserRequest):
        if request.headers.get("origin") != "http://" + host or request.headers.get("x-pvi-action") != "shutdown":
            return error_response(403, "请从本地 Home 关闭服务。")
        if request_shutdown is None or sessions is None:
            return error_response(409, "当前服务不由桌面启动器管理。")
        request_shutdown()
        return {"state": "STOP_REQUESTED"}

    @app.post("/ui-session")
    def unlock(request: BrowserRequest):
        if (
            sessions is None
            or request.headers.get("origin") != f"http://{host}"
            or request.headers.get("sec-fetch-site", "none") not in {"none", "same-origin"}
        ):
            return error_response(403, "请重新打开项目以建立会话。")
        scheme, _, ticket = request.headers.get("authorization", "").partition(" ")
        value = sessions.exchange(ticket) if scheme == "Bearer" and len(ticket) == 43 else None
        if value is None:
            return error_response(403, "启动票据已失效，请重新打开项目。")
        response = Response(status_code=204)
        response.set_cookie(cookie, value, httponly=True, samesite="strict")
        return response

    @app.get("/api/pvi/people-representatives")
    def people_representatives(mode: str, version: str, keys: str = Query(max_length=8192)):
        return pvi.read("/api/people/representatives?" + urlencode(dict(mode=mode,version=version,keys=keys)))

    @app.get("/api/pvi/people-status")
    def people_status():
        return pvi.read("/api/people/status")

    @app.get("/api/pvi/people")
    def people(mode: str="standard", membership_only: bool=False, face: str="", after: int = -1, page_version: str = "", group: str = ""):
        return pvi.read("/api/people?" + urlencode(dict(mode=mode, membership_only=membership_only, face=face, after=after, page_version=page_version, group=group)))

    @app.get("/api/pvi/people-groups")
    def people_groups(mode: str = "standard", q: str = "", cursor: str = "", selected: str = ""):
        return pvi.read("/api/people/groups?" + urlencode(dict(mode=mode, q=q, cursor=cursor, selected=selected)))

    @app.get("/api/pvi/people-neighbors")
    def people_neighbors(face: str, limit: int = 32):
        return pvi.read("/api/people/neighbors?" + urlencode(dict(face=face, limit=limit)))

    @app.get("/api/pvi/portrait/{face}")
    def portrait(face: str):
        if not re.fullmatch(r"[a-f0-9-]{36}-[0-9]+",face):
            raise PreviewError(404,"人物不可用")
        raw,mime=pvi.read("/api/people/portrait/"+face,image=True)
        return Response(raw,media_type=mime)

    @app.get("/api/pvi/people-asset/{aid}")
    def people_asset(aid: UUID):
        return pvi.read(f"/api/people/asset/{aid}")

    @app.get("/api/pvi/people-group-names")
    def people_group_names(q: str = Query(min_length=1, max_length=120), identities: bool = False):
        return pvi.read("/api/people/group-names?" + urlencode({"q": q, "identities": str(identities).lower()}))

    @app.get("/api/pvi/people-preflight/{identity}")
    def people_preflight(identity: UUID):
        return pvi.read(f"/api/people/preflight/{identity}")

    @app.get("/api/info")
    def info():
        return {
            "config": {
                "name": "Vistara-pvi",
                "enableSafety": False,
                "privileges": {
                    "posts:list": "anonymous",
                    "posts:view": "anonymous",
                    "tags:list": "anonymous",
                },
            }
        }

    def home_rule(state, available=None):
        if available is None:
            available = libraries()
        requested = [state.library] if state.library else sorted({item.library for item in state.folder_scopes if not item.exclude})
        if any(identity not in available for identity in requested):
            raise PreviewError(404, "所选合集未启用。")
        scoped = {
            "sort": state.order if state.order != "tags" else "imported_desc",
            "sort_keys": state.sort_keys or (["tags_asc"] if state.order == "tags" and state.group_by != "none" else []),
            "group_by": state.group_by,
            "library_ids": requested or (list(available) if len(available) <= 50 else []),
            "directory": state.directory,
            "folder_scopes": [item.model_dump() for item in state.folder_scopes
                              if not item.exclude or item.library in available],
            "folder_scope_empty": state.folder_scope_empty,
            "formats": [state.file_format] if state.file_format else [],
            "min_width": state.min_width,
            "min_bytes": state.min_bytes,
            "people_group": state.people_group,
            "people_version": state.people_version,
            "recursive": state.recursive,
            "imported_from": state.start,
            "imported_before": state.before,
            "imported_unknown": state.unknown,
        }
        clauses, tags, states = [], [], set()
        try:
            terms = HOME_TERMS.validate_json(state.terms) if state.terms else []
            if len(terms) > 12:
                raise ValueError("too many clauses")
            for term in terms:
                if term.field in {"tag", "canonical", "raw_tag"}:
                    tags.append(TagTerm(value=term.value, field=term.field, group=term.group).model_dump())
                elif term.field == "tagged":
                    if term.value not in {"yes", "no"}:
                        raise ValueError("invalid tag status")
                    states.add("ready" if (term.value == "yes") != (term.group == "exclude") else "not_ready")
                else:
                    clauses.append(
                        CatalogClause(
                            field=term.field,
                            value=term.value,
                            exclude=term.group == "exclude",
                            start=term.start,
                            before=term.before,
                        ).model_dump(mode="json")
                    )
            if len(states) > 1:
                raise PreviewError(422, "已打标与未打标筛选冲突，请移除一项。")
        except ValueError:
            raise PreviewError(422, "筛选条件无效，请核对命令模板（最多十二项）。") from None
        if clauses:
            scoped["catalog_clauses"] = clauses
        rule = search_rule("", state.source, json.dumps(tags), state.mode, scoped, next(iter(states), state.presence or None))
        if states and state.presence:
            rule["label_presence"] = state.presence
        if state.order == "tags" or any(key.startswith("tags_") for key in scoped["sort_keys"]):
            rule["order_by_tags"] = True
            if state.source not in {"any", "all"}:
                rule["prediction_scope"].update(
                    selection="FIXED_SOURCES", source_ids=[fixed_scope(state.source, active_models()[2])]
                )
        return rule

    @app.get("/api/pvi/collection-progress")
    def collection_progress():
        return pvi.read("/api/collections/progress")

    @app.get("/api/pvi/libraries")
    def preview_libraries():
        return {"items": [{"id": identity, "name": name} for identity, name in libraries().items()]}

    @app.get("/api/pvi/directories")
    def preview_directories(library: str, directory: str = "", q: str = "", cursor: str = ""):
        if library not in libraries():
            raise PreviewError(404, "图库未启用。")
        params = {"library_id": library, "directory": directory, "q": q, "limit": 75}
        if cursor:
            params["cursor"] = cursor
        return pvi.read("/api/browse/directories?" + urlencode(params))

    def gallery_filters(state):
        return {"sort_keys": state.sort_keys or [], "group_by": state.group_by}

    def ordered(state):
        return bool(state.sort_keys or state.group_by != "none")

    def scoped_mine(state):
        return ordered(state) or state.folder_scope_empty or bool(state.folder_scopes or state.library)

    def mine_gallery(state, **position):
        return pvi.read("/api/browse/gallery-scope", {
            "area": "mine", "filters": {**gallery_filters(state), "folder_scopes": [s.model_dump() for s in state.folder_scopes],
                "folder_scope_empty": state.folder_scope_empty, "recursive": state.recursive,
                "library_ids": [state.library] if state.library else [], "directory": state.directory},
            "view": state.view, "sort": state.sort, "rating": state.rating,
            "start": state.history_start, "before": state.history_before,
            "album": str(state.personal_album) if state.personal_album else None,
            "limit": PAGE_SIZE, **position,
        })

    def people_gallery(selection, **position):
        try:
            if not isinstance(selection, dict):
                raise ValueError("invalid selection")
            scope = HomeState.model_validate({
                **{key: selection[key] for key in (
                    "sort_keys", "group_by", "terms", "presence", "source", "folder_scopes", "folder_scope_empty", "recursive",
                ) if key in selection},
                "mode": selection.get("match", "AND"),
            })
            keys = scope.sort_keys or []
            if len({key.rsplit("_", 1)[0] for key in keys}) != len(keys):
                raise ValueError("repeated sort")
            mode, group = selection.get("mode") or "standard", selection.get("group") or ""
        except (ValueError, AttributeError):
            raise PreviewError(422, "人物浏览参数无效。") from None
        return pvi.read("/api/browse/gallery-scope", {
            "area": "people", **home_rule(scope),
            "mode": mode, "group": group, "limit": PAGE_SIZE, **position,
        })

    @app.post("/api/pvi/people-expand")
    def expand_people(body: dict, request: BrowserRequest):
        if request.headers.get("origin") != f"http://{host}":
            raise PreviewError(403, "只允许在本机图库筛选人物。")
        if body.get("action") == "search":
            try:
                scope = HomeState.model_validate(body.pop("scope", {}))
            except ValueError:
                raise PreviewError(422, "请核对人物筛选条件。") from None
            body["rule"] = home_rule(scope) if (scope.terms not in ("", "[]") or scope.presence or
                scope.folder_scopes or scope.library or scope.folder_scope_empty or scope.file_format) else None
        return pvi.read("/api/people/expand", body, timeout=90)

    @app.post("/api/pvi/people-match")
    def people_match(body: PeopleMatch, request: BrowserRequest):
        if request.headers.get("origin") != f"http://{host}":
            raise PreviewError(403, "只允许在本机图库筛选人物。")
        return people_gallery(body.state, match_assets=list(map(str, body.assets)))

    @app.get("/api/pvi/people-ordered")
    def people_ordered(state: str = Query(max_length=16000), offset: int = Query(0, ge=0),
                       resume: UUID | None = None, match_assets: str | None = Query(None, max_length=3551)):
        try:
            selection = json.loads(state)
        except ValueError:
            raise PreviewError(422, "人物浏览参数无效。") from None
        if match_assets is not None:
            try:
                assets = [str(UUID(value)) for value in match_assets.split(",") if value]
                if len(assets) > 96:
                    raise ValueError("too many assets")
            except ValueError:
                raise PreviewError(422, "图片筛选参数无效。") from None
            return people_gallery(selection, match_assets=assets)
        page = people_gallery(selection, offset=offset, resume=str(resume) if resume else None)
        return {
            "items": [post_record(row) | {"faceCount": row["face_count"]} for row in page["items"]],
            "offset": page["page_offset"], "total_count": page["total_count"], "limit": PAGE_SIZE,
            "page_version": page["page_version"],
        }

    @app.get("/api/pvi/library-items")
    def home_items(state: str = "", home_view: str | None = Query(None, max_length=160),
                   resume: UUID | None = None):
        current = home_state(state)
        if current.tab != "mine":
            available = libraries()
            rule = home_rule(current, available)
            if current.people_group:
                page, _ = read_page(rule, "", current.offset, clamp=True)
            else:
                target = "/api/browse/home?bootstrap=true&explanations=false"
                expected = home_view or current.browse_version
                if expected:
                    target += "&" + urlencode({"view": expected})
                if resume:
                    target += "&" + urlencode({"resume": str(resume)})
                page = pvi.read(target, {**rule, "limit": PAGE_SIZE, "page_offset": current.offset})
            return {
                "offset": page["page_offset"],
                "total_count": page["total_count"],
                "limit": PAGE_SIZE,
                "unknown": page.get("query_unknown_count", 0),
                "library_name": available.get(current.library),
                "folder_names": [
                    available.get(item.library, item.library) + (" / " + item.directory if item.directory else "")
                    for item in current.folder_scopes
                ],
                "items": [post_record(row) for row in page["items"]],
                "home_view": page.get("home_view"),
                **({"resume_found": page["resume_found"]} if "resume_found" in page else {}),
            }
        if scoped_mine(current):
            page = mine_gallery(current, offset=current.offset)
            return {
                **page, "offset": page["page_offset"], "limit": PAGE_SIZE,
                "items": [{**row, **post_record(row)} for row in page["items"]],
            }
        params = {"view": current.view, "sort": current.sort, "limit": PAGE_SIZE}
        for key, value in (
            ("rating", current.rating),
            ("start", current.history_start),
            ("before", current.history_before),
        ):
            if value is not None:
                params[key] = value
        page = pvi.read("/api/browse/personal?" + urlencode({**params, "page_offset": current.offset}))
        if current.view == "favorites" and current.personal_album:
            identity = current.personal_album
            album = pvi.read(f"/api/manual-albums/{identity}")
            selected = pvi.read(f"/api/manual-albums/{identity}/members?" + urlencode({
                "visibility": "VISIBLE", "limit": PAGE_SIZE, "page_offset": current.offset,
            }))
            selected["summary"] = page["summary"]
            page = selected
        else:
            album = None
        return {
            "offset": page["page_offset"],
            "limit": PAGE_SIZE,
            "total_count": page["total_count"],
            "summary": page["summary"],
            "previous_history_at": page.get("previous_history_at"),
            "album_name": album["name"] if album else None,
            "items": [
                {
                    **item,
                    "id": item["asset_id"],
                    "displayName": item.get("display_name") or f"精选集图片 {item.get('position', '')}",
                    "thumbnailUrl": f"/media/{item['asset_id']}/thumbnail",
                }
                for item in page["items"]
            ],
        }

    def posts_rule(query, source, terms, mode, sort):
        rule = search_rule(query, source, terms, mode)
        if sort == "tags":
            rule["order_by_tags"] = True
            if not parse_terms(query, terms) and source in {"wd", "pixai"}:
                sid = fixed_scope(source, active_models()[2])
                rule["prediction_scope"].update(selection="FIXED_SOURCES", source_ids=[sid])
        else:
            rule["filters"] = {**rule["filters"], "sort": sort}
        return rule

    @app.get("/api/posts")
    def posts(
        query: str = "",
        source: Source = "any",
        offset: int = 0,
        snapshot: str = "",
        terms: str = "",
        mode: Literal["AND", "OR"] = "AND",
        sort: PostSort = "imported_desc",
    ):
        page, identity = read_page(posts_rule(query, source, terms, mode, sort), snapshot, offset)
        return {
            "total": page["total_count"],
            "offset": offset,
            "limit": PAGE_SIZE,
            "snapshot": identity,
            "projection": page.get("projection_version"),
            "sourceSet": page.get("source_set_id"),
            "aliasRevision": page.get("tag_aliases_revision"),
            "unknown": page.get("query_unknown_count", 0),
            "expression": page["canonical_text"],
            "results": [post_record(item) for item in page["items"]],
        }

    @app.get("/api/post/{aid}")
    def post(aid: UUID, request: BrowserRequest):
        elapsed("dispatch", request.state.admitted)
        with measure("lookup"):
            detail, file = asset(aid)
        record = post_record(detail, file["size"])
        record["previewBinding"] = preview_binding(file)
        return record

    @app.get("/api/pvi/feedback/{aid}")
    def read_feedback(aid: UUID):
        asset(aid)
        return pvi.read(f"/api/assets/{aid}/feedback")

    @app.post("/api/pvi/feedback/{aid}")
    def write_feedback(aid: UUID, change: FeedbackChange, request: BrowserRequest):
        if request.headers.get("origin") != f"http://{host}":
            raise PreviewError(403, "仅本机图库页面可以修改个人状态。")
        try:
            key = str(UUID(request.headers.get("idempotency-key", "")))
        except ValueError:
            raise PreviewError(422, "请求标识无效。") from None
        asset(aid)
        return pvi.read(f"/api/assets/{aid}/feedback", change.model_dump(exclude_unset=True), operation=key)

    @app.get("/api/post/{aid}/around")
    def around(
        aid: UUID,
        query: str = "",
        source: Source = "any",
        snapshot: str = "",
        terms: str = "",
        mode: Literal["AND", "OR"] = "AND",
        home: str = "",
        people: str = Query("", max_length=16000),
        sort: PostSort = "imported_desc",
    ):
        try:
            return adjacent(aid, query, source, snapshot, terms, mode, home, people, sort)
        except PreviewError as exc:
            if exc.status not in (404, 409):
                raise
            # A missing anchor can mean the asset moved or simply stopped matching.
            try:
                asset(aid)
            except PreviewError as availability:
                if availability.status == 404:
                    raise PreviewError(404, "当前原图已移走或不可用。", "NAVIGATION_FILE_UNAVAILABLE") from None
                raise
            if exc.code in {"ASSET_FILE_MISSING", "ASSET_CONTENT_CHANGED"}:
                raise PreviewError(404, "当前原图已移走或不可用。", "NAVIGATION_FILE_UNAVAILABLE") from None
            raise PreviewError(409, "当前浏览范围已更新。", "NAVIGATION_SCOPE_CHANGED") from None

    def adjacent(aid, query, source, snapshot, terms, mode, home, people, sort):
        state = home_state(home) if home else None
        if people:
            try:
                selection = json.loads(people)
                params = {"mode": selection.get("mode") or "standard", "group": selection.get("group") or ""}
            except (ValueError, AttributeError):
                raise PreviewError(422, "人物浏览参数无效。") from None
            filtered = (selection.get("folder_scopes") or selection.get("folder_scope_empty") or selection.get("presence")
                        or selection.get("terms") not in (None, "", "[]"))
            sorted_originals = selection.get("view") == "originals" and (
                selection.get("sort_keys") or selection.get("group_by", "none") != "none"
            )
            if filtered or sorted_originals:
                return detail_around(people_gallery(selection, anchor=str(aid)))
            return detail_around(pvi.read(f"/api/people/around/{aid}?" + urlencode(params)))
        if state and state.tab == "mine":
            asset(aid)
            if scoped_mine(state):
                return detail_around(mine_gallery(state, anchor=str(aid)))
            if state.view == "favorites" and state.personal_album:
                album_id = state.personal_album
                album = pvi.read(f"/api/manual-albums/{album_id}")
                origin = {"kind": "MANUAL_ALBUM", "album_id": album_id, "visibility": "VISIBLE",
                          "expected_album_revision": album["revision"]}
                return detail_around(pvi.read("/api/browse/navigation/adjacent", {
                    "version": 1, "action": "OPEN", "origin": origin, "current_asset_id": str(aid),
                }))
            params = {"view": state.view, "sort": state.sort, "anchor": str(aid)}
            for key, value in (("rating", state.rating), ("start", state.history_start),
                               ("before", state.history_before)):
                if value is not None:
                    params[key] = value
            return detail_around(pvi.read("/api/browse/personal?" + urlencode(params)))
        rule = home_rule(state) if state else posts_rule(query, source, terms, mode, sort)
        uses_tags = rule["filter_query"] or rule.get("tag_status") or rule.get("order_by_tags")
        # Snapshotless Home navigation resolves and validates the current publication
        # within the adjacent request. Posts snapshots also bind the saved query identity.
        page = read_page(rule, snapshot)[0] if snapshot and uses_tags else None
        origin = {"kind": "CATALOG", "filters": rule["filters"]}
        if uses_tags:
            origin = {
                "kind": "QUERY",
                **rule,
                **({
                    "expected_projection_id": page["projection_version"],
                    "expected_source_set_id": page["source_set_id"],
                    "expected_tag_aliases_revision": page.get("tag_aliases_revision"),
                } if page is not None else {}),
            }
        result = pvi.read(
            "/api/browse/navigation/adjacent?include_span=true",
            {"version": 1, "action": "OPEN", "origin": origin, "current_asset_id": str(aid)},
        )
        if snapshot:
            read_page(rule, snapshot)
        return detail_around(result)

    @app.get("/api/pvi/published/{aid}")
    def published(aid: UUID, projection: str | None = None):
        asset(aid)
        current, source_set, active = active_models()
        if projection and current != projection:
            raise PreviewError(409, "图片的发布投影已变化，请重新搜索。")
        result = pvi.read(f"/api/browse/assets/{aid}/published-tags?" + urlencode({"projection_id": current}))
        if result["source_set_id"] != source_set:
            raise PreviewError(409, "活动来源已变化，请重新搜索。")
        names = {item["source_id"]: item["key"] for item in active}
        return {**result, "models": names}

    @app.get("/api/pvi/home-view")
    def home_view_state(view: str = Query(..., max_length=160)):
        return pvi.read("/api/browse/home-view?" + urlencode({"view": view}))

    @app.get("/api/pvi/path-suggestions")
    def path_suggestions(field: Literal["name", "folder"], q: str = Query(min_length=1, max_length=128)):
        return pvi.read("/api/browse/path-suggestions?" + urlencode({"field": field, "q": q}))

    @app.get("/api/pvi/tag-index")
    def tag_index(
        source: Source = "any",
        category: Literal["artist", "character", "copyright", "general", "meta", "rating"] | None = None,
        q: str = "",
        cursor: str | None = None,
        asset_id: UUID | None = None,
        projection: str | None = None,
        alias: int | None = None,
        home_view: str | None = Query(None, max_length=160),
        first_paint: bool = False,
    ):
        if asset_id:
            asset(asset_id)
        current, _, active = active_models()
        if projection and current != projection:
            raise PreviewError(409, "发布投影已变化，请重新搜索。")
        params = {"source": fixed_scope(source, active), "projection_id": current, "q": q}
        if category:
            params["category"] = category
        if home_view:
            params["home_view"] = home_view
        if asset_id:
            params["asset_id"] = str(asset_id)
            params["limit"] = 100
            if first_paint:
                params["first_paint"] = "true"
        if cursor:
            params["cursor"] = cursor
        result = pvi.read("/api/browse/tag-index?" + urlencode(params),
                          timeout=240 if asset_id and not first_paint else 30)
        if alias is not None and result["alias_revision"] != alias:
            raise PreviewError(409, "别名已变化，请重新搜索。")
        return {**result, "models": {item["source_id"]: item["key"] for item in active}}

    @app.get("/api/pvi/models")
    def catalogue_models():
        return {"items": models()}

    @app.get("/api/pvi/catalogue")
    def catalogue(model: str, q: str = "", category: str = "", cursor: str | None = None, limit: int = 100, exact: bool = False):
        entry = next((row for row in models() if row["fingerprint"] == model), None)
        if not entry or not 1 <= limit <= 200 or len(q) > 128:
            raise PreviewError(422, "词表模型或查询条件无效。")
        params = {"match_names": "true", "include_hits": "true", "sort": "hits", "limit": limit, "q": q}
        if exact:
            params["exact"] = "true"
        if category:
            params["category"] = category
        if cursor:
            params["cursor"] = cursor
        return pvi.read(f"/api/tags/predictors/{model}/catalogue?" + urlencode(params))

    @app.post("/api/pvi/psd-preview/{session}/{action}")
    def psd_preview(session: UUID, action: Literal["open", "render", "original", "original-region", "touch", "close"],
                    body: dict, request: BrowserRequest):
        if request.headers.get("origin") != f"http://{host}":
            raise PreviewError(403, "只允许本机图库界面打开 PSD 预览。")
        path = f"/api/psd-preview/{session}/{action}"
        if action in {"render", "original", "original-region"}:
            raw, mime = pvi.read(path, body, image=True, timeout=40)
            return Response(raw, media_type=mime)
        return pvi.read(path, body, timeout=45 if action == "open" else 8)

    @app.get("/api/pvi/fullscreen-revision")
    def fullscreen_revision():
        return pvi.read("/api/browse/fullscreen-revision", timeout=3)

    @app.get("/media/digikam/{library_id}")
    def digikam_thumbnail(library_id: UUID, path: str = Query(max_length=4096)):
        params = urlencode({"path": path})
        raw, mime = pvi.read(f"/api/collections/digikam/catalog/{library_id}/thumbnail?{params}", image=True)
        return Response(raw, media_type=mime, headers={"Cache-Control": "no-store"})

    @app.get("/media/{aid}/{variant}")
    def media(
        browser_request: BrowserRequest, aid: UUID, variant: Literal["thumbnail", "original", "detail", "psd-composite", "animation"],
        priority: Literal["legacy", "foreground", "prefetch", "adjacent"] = "legacy",
        cached_only: bool = False,
    ):
        elapsed("dispatch", browser_request.state.admitted)
        headers = {}
        if variant == "thumbnail":
            try:
                raw, mime = (read_thumbnail(str(aid)) if read_thumbnail else
                             pvi.read(f"/api/browse/assets/{aid}/thumbnail", image=True))
            except PVIError as exc:
                raise PreviewError(exc.status, exc.message, exc.code) from exc
        elif navigation and variant in {"detail", "psd-composite"}:
            # The normal browser host/cookie checks have already run here.
            # Keep signed tickets and all source / stamp checks in the same Core.
            for attempt in range(2):
                try:
                    start = perf_counter()
                    current = navigation.desktop_ticket(str(aid), variant)
                    if variant == "detail":
                        if cached_only and current["renditions"]["fit1600"]["state"] != "READY":
                            return Response(status_code=204)
                        if priority in {"prefetch", "adjacent"} and current["format"] in {"PSD", "GIF", "WEBP"}:
                            return Response(status_code=204)
                    issued = perf_counter()
                    response = navigation.media(current["media_ticket"], variant, priority=priority)
                    if response is None:
                        return Response(status_code=202)
                    raw, mime, _ = response
                    media_ms = (perf_counter() - issued) * 1000
                    headers["Server-Timing"] = f"ticket;dur={(issued-start)*1000:.2f}, media;dur={media_ms:.2f}"
                    headers["X-PVI-Preview-Binding"] = preview_binding(current)
                    headers["X-PVI-Image-Name"] = quote(current["display_name"], safe="")
                    headers["X-PVI-Image-Format"] = current["format"]
                    break
                except PVIError as exc:
                    if attempt or exc.code != "NAVIGATION_STALE":
                        raise PreviewError(exc.status, exc.message, exc.code) from exc
        elif cached_only:
            return Response(status_code=204)
        else:
            request = {
                "version": 1,
                "action": "OPEN",
                "origin": {"kind": "CATALOG", "filters": catalog_filters()},
                "current_asset_id": str(aid),
            }
            path = "/api/browse/navigation/detail?asset_only=true" + ("&original=true" if variant in {"original", "animation"} else "")
            for attempt in range(2):
                try:
                    start = perf_counter()
                    result = pvi.read(path, request)
                    if (variant == "detail" and priority in {"prefetch", "adjacent"}
                            and result["current"]["format"] in {"PSD", "GIF", "WEBP"}):
                        # A speculative detail would run the wrong decoder for
                        # composites, or consume the animation budget.
                        return Response(status_code=204)
                    if variant == "animation":
                        if gif_playback is None:
                            raise PreviewError(503, "动画播放暂不可用")
                        return GifPlaybackResponse(gif_playback(result["current"]["media_ticket"]))
                    token_ready = perf_counter()
                    params = urlencode({"ticket": result["current"]["media_ticket"], "variant": variant})
                    if variant == "detail" and priority != "legacy":
                        params += "&priority=" + priority
                    raw, mime, timing = pvi.read(f"/api/browse/media?{params}", image=True, timed=True)
                    if raw is None:
                        return Response(status_code=202)
                    headers["Server-Timing"] = (
                        f"ticket;dur={(token_ready-start)*1000:.2f}, "
                        f"media;dur={(perf_counter()-token_ready)*1000:.2f}" + (", " + timing if timing else "")
                    )
                    headers["X-PVI-Preview-Binding"] = preview_binding(result["current"])
                    headers["X-PVI-Image-Name"] = quote(result["current"]["display_name"], safe="")
                    headers["X-PVI-Image-Format"] = result["current"]["format"]
                    break
                except PreviewError as exc:
                    if attempt or exc.code != "NAVIGATION_STALE":
                        raise
        return Response(raw, media_type=mime, headers=headers)

    @app.get("/{path:path}")
    def client(path: str, request: BrowserRequest):
        if path == "session":
            return FileResponse(Path(__file__).with_name("session.htm"), media_type="text/html")
        if path == "session.js":
            return FileResponse(Path(__file__).with_name("session.js"), media_type="text/javascript")
        if path.split("/", 1)[0] in {"albums", "annotations", "evaluation"} or path.startswith("browse/selections/"):
            return Response('<meta charset="utf-8"><p>此旧版页面已退役。</p><a href="/">返回图库</a>',
                            status_code=410, media_type="text/html")
        if path in ("browse", "search", "tag-preview", "tag-browse-preview", "index.html", "index.htm"):
            return RedirectResponse("/")
        if path == "tags" or re.fullmatch(r"tags/[a-z_]+=.+", path):
            return RedirectResponse("/?"+urlencode({"state":json.dumps({"tab":"tags"})}))
        if path == "imports":
            return RedirectResponse("/setting")
        if path == "jobs" or path.startswith(("imports/", "jobs/")):
            return RedirectResponse("/?"+urlencode({"state":json.dumps({"tab":"tags"})}))
        asset_link = re.fullmatch(r"assets/([0-9a-fA-F-]{36})", path)
        if asset_link:
            return RedirectResponse("/post/" + asset_link[1])
        if path == "posts" or path.startswith("posts/"):
            raw = request.scope["raw_path"].decode("ascii").partition("/posts/")[2]
            params = {
                key: unquote(value)
                for entry in raw.split(";")
                for key, sep, value in [entry.partition("=")]
                if sep
            }
            state = {k: params[k] for k in ("terms", "source", "mode", "offset") if k in params}
            if params.get("query") and not state.get("terms"):
                state["terms"] = json.dumps([{"value": params["query"], "field": "tag", "group": "include"}])
            if "sort" in params:
                state["order"] = params["sort"]
            return RedirectResponse("/?" + urlencode({"state": json.dumps(state)}) if state else "/")
        if path == "library" or path.startswith("library/"):
            state = request.query_params.get("state")
            if path.startswith("library/state="):
                state = path.removeprefix("library/state=")
            return RedirectResponse("/?" + urlencode({"state": state}) if state else "/")
        if (
            path == ""
            or path in {"setting", "system"}
            or re.fullmatch(r"post/[0-9a-f-]{36}(/[a-z_]+=.+)?", path)
        ):
            if not (dist / "index.htm").is_file():
                return error_response(503, "缺少 Szurubooru 客户端构建。")
            if sessions is not None and not valid_cookie(request):
                return FileResponse(Path(__file__).with_name("session.htm"), media_type="text/html")
            return FileResponse(dist / "index.htm")
        file = (dist / path).resolve()
        if not file.is_relative_to(dist) or not file.is_file():
            return Response(status_code=404)
        return FileResponse(file)

    return app


