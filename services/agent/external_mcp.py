"""Loopback-only external MCP listener with per-project authorization."""

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import socket
import threading
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

import uvicorn
from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from pvi_core.assets.raster import MIME
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link
from services.agent.client import AgentClient
from services.agent.mcp_server import create_server

MCP_PORT = 47861
MAX_ORIGINAL_BYTES = 64 * 1024**2
ASSET_FIELDS = {"asset_id", "display_name", "format", "width", "height", "size",
                "library_id", "imported_at", "rating", "favorite", "matched_evidence",
                "match_explanation"}


class ExternalReader:
    def __init__(self, container):
        self.container = container
        self.local = AgentClient(container.settings)

    def collections(self):
        c = self.container
        with c.store.read() as tx:
            return [{"library_id": row["library_id"], "display_name": row["display_name"]}
                    for row in c.assets.libraries(tx) if row["enabled"]]

    def call(self, operation, **kwargs):
        if operation == "libraries":
            return {"items": self.collections()}
        if operation == "asset":
            return self.original_info(kwargs["path"]["asset_id"], descriptor=False)
        if operation == "search":
            result = self.local.call(operation, **kwargs)
            return {name: result[name] for name in ("total_count", "count", "next_cursor", "query_unknown_count",
                                                    "unknown_count", "canonical_text") if name in result} | {
                "items": [{key: item[key] for key in ASSET_FIELDS if key in item} for item in result["items"]]
            }
        if operation == "resolve_tag_name":
            return self.local.call(operation, **kwargs)
        raise PVIError("READ_ONLY", "External MCP operation is not available", 403)

    def _binding(self, tx, asset_id):
        c = self.container
        try:
            asset_id = str(UUID(asset_id))
        except ValueError as exc:
            raise PVIError("ASSET_NOT_FOUND", "图片不可用。", 404) from exc
        data = c.assets.detail(tx, asset_id)
        file = next((row for row in data["files"] if row["enabled"] and row["status"] == "AVAILABLE"), None)
        if data["hidden"] or not file:
            raise PVIError("ASSET_NOT_FOUND", "图片不可用。", 404)
        library = c.assets.library(tx, file["library_id"])
        item = {"asset_id": asset_id, "library_id": file["library_id"], "file_id": file["file_id"],
                "file_revision": file["revision"], "library_revision": library["revision"]}
        binding = c.assets.navigation_file(tx, item, data["sha256"])
        info = {"asset_id": asset_id, "library_id": file["library_id"], "filename": Path(binding["path"]).name,
                "format": data["format"], "width": data["width"], "height": data["height"],
                "mime_type": MIME[data["format"]], "byte_length": binding["size"], "sha256": data["sha256"]}
        return info, item, binding

    def original_info(self, asset_id, descriptor=True):
        with self.container.store.read() as tx:
            info, _, _ = self._binding(tx, asset_id)
        if descriptor:
            self._check_size(info["byte_length"])
            info["download_path"] = "/originals/" + info["asset_id"]
        return info

    @staticmethod
    def _check_size(size):
        if not isinstance(size, int) or not 0 < size <= MAX_ORIGINAL_BYTES:
            raise PVIError("ORIGINAL_SIZE_LIMIT", "原文件超出此次外部读取的 64 MiB 限额。", 413)

    def original(self, asset_id, authorized):
        c = self.container
        with c.store.read() as tx:
            info, item, binding = self._binding(tx, asset_id)
        self._check_size(info["byte_length"])
        result = io.BytesIO()

        def check():
            if not authorized():
                raise PVIError("MCP_REVOKED", "外部访问已关闭或撤销。", 401)

        c.assets.files.stream_source(Path(binding["path"]), Path(binding["root"]), MAX_ORIGINAL_BYTES,
                                     expected=info["sha256"], output=result, guard=check)
        with c.store.read() as tx:
            c.assets.navigation_file(tx, item, info["sha256"])
        check()
        return info, result.getvalue()


class OriginalResponse(Response):
    def __init__(self, raw, info, slots):
        self.slots = slots
        super().__init__(raw, media_type=info["mime_type"], headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(info["filename"], safe=""),
            "X-Content-Type-Options": "nosniff",
        })

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.slots.release()


class ExternalMCP:
    def __init__(self, container, protect, port=MCP_PORT):
        self.reader = ExternalReader(container)
        self.directory = container.settings.data_dir
        self.file = self.directory / "config" / "external-mcp.json"
        self.identity = hashlib.sha256(os.fsencode(os.path.normcase(str(self.directory)))).hexdigest()
        self.stop_file = self.directory / "runtime" / "stop.request"
        self.protect = protect
        self.port = port
        self.hosts = {f"{host}:{port}" for host in ("127.0.0.1", "localhost", "host.docker.internal")}
        self.runtime = (False, None)
        self.lock = threading.RLock()
        self.download_slots = threading.BoundedSemaphore(2)
        self.server = None
        self.thread = None
        self.error = ""
        try:
            if self.file.exists():
                if has_link(self.file) or self.file.stat().st_size > 4096:
                    raise ValueError("invalid external settings file")
                state = json.loads(self.file.read_text(encoding="utf-8"))
                digest = state["digest"]
                if (state["project"] != self.identity or type(state["enabled"]) is not bool or
                        (digest is not None and not re.fullmatch(r"[0-9a-f]{64}", digest))):
                    raise ValueError("invalid external settings")
                self.runtime = state["enabled"], digest
        except (OSError, TypeError, ValueError, KeyError):
            self.error = "本项目的 MCP 授权记录不可用，请重新授权。"

    def _save(self, enabled, digest):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        temp = self.file.with_name(f".external-mcp-{secrets.token_hex(8)}.tmp")
        try:
            temp.touch(exist_ok=False)
            self.protect(temp)
            with temp.open("w", encoding="utf-8") as stream:
                json.dump({"project": self.identity, "enabled": enabled, "digest": digest}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.file)
        finally:
            temp.unlink(missing_ok=True)
        self.runtime = enabled, digest

    def _authorized(self, supplied):
        enabled, digest = self.runtime
        return bool(enabled and digest and supplied and not self.stop_file.exists()
                    and hmac.compare_digest(digest, supplied))

    def application(self):
        from mcp.server.transport_security import TransportSecuritySettings

        mcp = create_server(self.reader, read_only=True, external=True, json_response=True, stateless_http=True,
                            max_request_body_size=64 * 1024,
                            transport_security=TransportSecuritySettings(allowed_hosts=sorted(self.hosts)))
        app = mcp.streamable_http_app()
        app.router.routes.append(Route("/originals/{asset_id}", self.download, methods=["GET"]))

        async def secured(scope, receive, send):
            if scope["type"] != "http":
                return await app(scope, receive, send)
            headers = Headers(scope=scope)
            if headers.get("host", "").lower() not in self.hosts or "origin" in headers:
                return await Response(status_code=403)(scope, receive, send)
            prefix, _, token = headers.get("authorization", "").partition(" ")
            digest = (hashlib.sha256(token.encode()).hexdigest()
                      if prefix.lower() == "bearer" and re.fullmatch(r"[A-Za-z0-9_-]{43}", token) else "")
            if not self._authorized(digest):
                return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            scope["state"] = dict(scope.get("state", {}), mcp_digest=digest)
            denied = False

            async def send_authorized(message):
                nonlocal denied
                if message["type"] == "http.response.start" and not self._authorized(digest):
                    denied = True
                    await Response(status_code=401)(scope, receive, send)
                if not denied:
                    await send(message)

            await app(scope, receive, send_authorized)

        return secured

    async def download(self, request: Request):
        if request.method != "GET":
            return Response(status_code=405)
        if not self.download_slots.acquire(blocking=False):
            return Response(status_code=429)
        try:
            info, raw = await run_in_threadpool(self.reader.original, request.path_params["asset_id"],
                                               lambda: self._authorized(request.state.mcp_digest))
            return OriginalResponse(raw, info, self.download_slots)
        except PVIError as exc:
            self.download_slots.release()
            return JSONResponse({"error": exc.code}, status_code=exc.status)
        except BaseException:
            self.download_slots.release()
            raise

    def start(self):
        with self.lock:
            if not all(self.runtime) or self.stop_file.exists():
                return
            if self.thread and self.thread.is_alive():
                return
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind(("127.0.0.1", self.port))
                application = self.application()
                server = uvicorn.Server(uvicorn.Config(
                    application, host="127.0.0.1", port=self.port, access_log=False,
                    log_level="warning", proxy_headers=False, timeout_keep_alive=3,
                    timeout_graceful_shutdown=1, limit_concurrency=12,
                ))
            except OSError:
                listener.close()
                self.error = f"MCP 无法监听固定端口 {self.port}。请检查是否已有监听。"
                return
            except ImportError:
                listener.close()
                self.error = "MCP 运行依赖未安装。"
                return
            except (RuntimeError, ValueError, TypeError):
                listener.close()
                self.error = "MCP 启动配置无效，请检查安装版本。"
                return
            self.error = ""
            self.server = server

            def listen():
                try:
                    server.run(sockets=[listener])
                except (OSError, RuntimeError, SystemExit):
                    self.error = f"MCP 在端口 {self.port} 上启动失败。"
                finally:
                    listener.close()

            self.thread = threading.Thread(target=listen, daemon=True, name="pvi-external-mcp")
            self.thread.start()

    def stop(self):
        with self.lock:
            if self.server:
                self.server.should_exit = True
            if self.thread:
                self.thread.join(2)

    def status(self):
        with self.lock:
            enabled, digest = self.runtime
            if self.error:
                state = "ERROR"
            elif not enabled:
                state = "OFF"
            elif not digest:
                state = "NEEDS_CREDENTIAL"
            elif self.thread and self.thread.is_alive():
                state = "RUNNING" if self.server.started else "STARTING"
            else:
                state = "ERROR"
            return {"enabled": enabled, "has_credential": bool(digest), "state": state,
                    "message": self.error, "project": self.directory.name,
                    "collections": self.reader.collections(),
                    "url": f"http://host.docker.internal:{self.port}/mcp"}

    def control(self, action):
        with self.lock:
            enabled, digest = self.runtime
            token = None
            if action == "disable":
                enabled = False
            elif action == "revoke":
                digest = None
            elif action in {"enable", "rotate"}:
                if action == "enable":
                    enabled = True
                if not digest or action == "rotate":
                    token = secrets.token_urlsafe(32)
                    digest = hashlib.sha256(token.encode()).hexdigest()
            else:
                raise PVIError("MCP_ACTION_INVALID", "未知的 MCP 操作。", 422)
            try:
                self._save(enabled, digest)
            except (OSError, RuntimeError) as exc:
                raise PVIError("MCP_SETTINGS_UNAVAILABLE", "无法保存本项目的 MCP 授权设置。", 409) from exc
            self.error = ""
            if enabled and digest:
                self.start()
            else:
                self.stop()
            result = self.status()
            return result | ({"credential": token} if token else {})
