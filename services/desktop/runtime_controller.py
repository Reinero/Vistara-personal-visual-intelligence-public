"""Launch the existing supervisor and verify its protected, authenticated session.

No process is killed by a PID read from disk. Offline actions use the same locks
as the supervisor/worker, including after an unclean shutdown.
"""

import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import ExitStack, contextmanager
from pathlib import Path

from filelock import FileLock, Timeout

from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.platform.config import load_settings
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.platform.http_io import read_bounded

ROOT = Path(__file__).resolve().parents[2]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@contextmanager
def offline(settings, *, create=False):
    """Refuse active API or worker rather than bypass their ownership."""
    data = settings.data_dir
    if has_link(data) or has_link(data / "runtime"):
        raise PVIError("DATA_DIRECTORY_UNSAFE", "数据目录不能包含链接或重解析点", 409)
    if not data.exists() and not create:
        raise PVIError("DATA_DIRECTORY_MISSING", "数据目录不存在，请先初始化或重新选择", 409)
    data.mkdir(parents=True, exist_ok=True)
    with directory_guard(data):
        (data / "runtime").mkdir(exist_ok=True)
    try:
        with ExitStack() as stack:
            stack.enter_context(directory_guard(data))
            stack.enter_context(directory_guard(data / "runtime"))
            for path in (data / "app.lock", data / "runtime/worker.lock", data / "runtime/model-gpu.lock"):
                if has_link(path):
                    raise PVIError("DATA_DIRECTORY_UNSAFE", "锁文件路径异常", 409)
                stack.enter_context(FileLock(str(path), timeout=0))
            yield
    except Timeout as exc:
        raise PVIError("RUNTIME_BUSY", "请先停止服务，等待 API 和后台工作进程完全退出", 409) from exc


def initialize(settings):
    """Explicit first setup only; never migrate an existing database implicitly."""
    from pvi_core.bootstrap.container import build

    data = settings.data_dir
    if data.exists() and any(data.iterdir()):
        raise PVIError(
            "INITIALIZE_TARGET_NOT_EMPTY",
            "首次初始化只允许新目录或空目录；已有数据请直接启动或先备份迁移",
            409,
        )
    with offline(settings, create=True):
        # Recheck after acquiring locks in case another initializer won the race.
        if any(p.name not in {"app.lock", "runtime"} for p in data.iterdir()) or any(
            p.name not in {"worker.lock", "model-gpu.lock"} for p in (data / "runtime").iterdir()
        ):
            raise PVIError("INITIALIZE_TARGET_NOT_EMPTY", "目录已出现其他数据，未执行初始化", 409)
        c = build(settings, initialize=True)
        try:
            return {"data_dir": str(data), "schema": c.store.schema_version(), "state": "INITIALIZED"}
        finally:
            c.store.engine.dispose()


def write_profile(settings, destination):
    """Write a managed TOML profile without rewriting an imported config file."""
    destination = Path(destination).absolute()
    if has_link(destination):
        raise PVIError("CONFIG_PATH_UNSAFE", "配置目标不能是链接", 409)
    def section_lines(section, name=""):
        if name:
            yield ""
            yield f"[{name}]"
        for key, value in section.items():
            if not isinstance(value, dict):
                yield f"{key} = {json.dumps(value, ensure_ascii=False)}"
        for key, value in section.items():
            if isinstance(value, dict):
                yield from section_lines(value, f"{name}.{key}" if name else key)

    lines = list(section_lines(settings.model_dump(mode="json", exclude_none=True)))
    text = "\n".join(lines) + "\n"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with directory_guard(destination.parent):
        from pvi_core.kernel.types import uid

        temp = destination.parent / (uid() + ".tmp")
        created = False
        try:
            with temp.open("x", encoding="utf-8") as stream:
                created = True
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, destination)
        finally:
            if created:
                temp.unlink(missing_ok=True)
    return destination


def remember_profile(folder, config, *, opened=False):
    """Only replace the owned pointer; never follow an alias into another file."""
    from pvi_core.kernel.types import uid

    folder = Path(folder).absolute()
    path = folder / "last-profile.json"
    if has_link(path) or (path.exists() and path.stat().st_nlink != 1):
        raise PVIError("CONFIG_PATH_UNSAFE", "桌面配置指针路径异常，原文件未修改", 409)
    folder.mkdir(parents=True, exist_ok=True)
    with directory_guard(folder):
        if not opened and path.is_file() and path.stat().st_size <= 8192:
            try:
                prior = json.loads(path.read_text(encoding="utf8"))
            except ValueError:
                prior = None
            if isinstance(prior, dict) and prior.get("opened") is True:
                return
        temp, created = folder / (uid() + ".tmp"), False
        try:
            with temp.open("x", encoding="utf-8") as stream:
                created = True
                value = {"config": str(config)}
                if opened:
                    value["opened"] = True
                json.dump(value, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            if created:
                temp.unlink(missing_ok=True)


class RuntimeController:
    def __init__(self, *, read_opener=None):
        self.child = None
        self.read_opener = read_opener

    def probe(self, settings):
        session = self.core_session(settings)
        if session is not None:
            return {"status": session["status"]}

    def core_session(self, settings):
        """Read credentials for trusted Core API callers after checking the instance."""

        path = settings.data_dir / "runtime/session.json"
        try:
            if has_link(path) or path.stat().st_size > 8192 or path.stat().st_nlink != 1:
                return None
            with directory_guard(path.parent):
                session = json.loads(path.read_text(encoding="utf-8"))
            url = f"http://127.0.0.1:{settings.api.port}"
            if (
                not isinstance(session, dict)
                or session.get("url") != url
                or not isinstance(session.get("token"), str)
            ):
                return None
            if (
                not session["token"]
                or len(session["token"]) > 2048
                or not isinstance(session.get("epoch"), str)
            ):
                return None
            req = urllib.request.Request(
                url + "/api/runtime/status", headers={"Authorization": "Bearer " + session["token"]}
            )
            opener = self.read_opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
            with opener.open(req, timeout=1) as response:
                raw = read_bounded(response, 65536)
                if len(raw) > 65536:
                    return None
                status = json.loads(raw)
            if not isinstance(status, dict):
                return None
            if status.get("epoch") != session.get("epoch") or status.get("data_dir") != str(
                settings.data_dir
            ):
                return None
            return {"status": status, "origin": url, "token": session["token"]}
        except (OSError, ValueError, KeyError, PVIError, urllib.error.URLError, http.client.HTTPException):
            return None

    def _runtime_request(self, session, path, *, data=None, key=None, read=False):
        request = urllib.request.Request(
            session["origin"] + path,
            data=None if read else json.dumps(data or {"epoch": session["status"]["epoch"]}).encode(),
            headers={"Authorization": "Bearer " + session["token"], "Content-Type": "application/json"},
        )
        if key:
            request.add_header("Idempotency-Key", key)
        opener = self.read_opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )
        try:
            with opener.open(request, timeout=3) as response:
                return json.loads(read_bounded(response, 16384))
        except (OSError, ValueError, http.client.HTTPException):
            raise PVIError("RUNTIME_REQUEST_FAILED", "后台状态已变化，请刷新并重试。", 409) from None

    def _launch_descriptor(self, session):
        payload = self._runtime_request(session, "/api/runtime/ui-ticket")
        ticket = payload.get("ticket")
        if payload.get("epoch") != session["status"]["epoch"] or not isinstance(ticket, str) or len(ticket) != 43:
            raise PVIError("UI_TICKET_INVALID", "未收到有效的本机启动票据。", 409)
        return {
            "status": session["status"],
            "url": session["origin"] + "/session#ticket=" + ticket,
            "expires_in": payload["expires_in"],
        }

    def start(self, config, timeout=30):
        settings = load_settings(Path(config))
        if not (settings.data_dir / "db/pvi.sqlite3").is_file():
            if self.child is not None and self.child.poll() is None:
                raise PVIError("START_PENDING", "上次启动仍在进行，请稍后重试。", 409)
            raise PVIError("INITIALIZATION_REQUIRED", "请先初始化新数据目录，或选择已有数据配置", 409)
        runtime = settings.data_dir / "runtime"
        with directory_guard(settings.data_dir):
            runtime.mkdir(exist_ok=True)
        lock = runtime / "launch.lock"
        try:
            with directory_guard(runtime):
                if has_link(lock):
                    raise PVIError("DATA_DIRECTORY_UNSAFE", "启动锁路径异常", 409)
                with FileLock(str(lock), timeout=timeout):
                    return self._start(config, settings, timeout)
        except Timeout as exc:
            raise PVIError("START_PENDING", "另一个启动请求仍在准备服务，请稍后重试。", 409) from exc

    def _start(self, config, settings, timeout):
        existing = self.core_session(settings)
        if existing:
            if existing["status"].get("stopping"):
                raise PVIError("START_PENDING", "后台正在安全退出，请等待后重新打开。", 409)
            if (
                existing["status"].get("config_digest")
                != hashlib.sha256(settings.model_dump_json().encode()).hexdigest()
            ):
                raise PVIError(
                    "CONFIG_RESTART_REQUIRED", "服务仍使用原配置；请停止服务后再按当前配置启动", 409
                )
            if existing["status"].get("web_client") != "szurubooru" or existing["status"].get("schema") != SCHEMA_HEAD:
                raise PVIError("CONFIG_RESTART_REQUIRED", "旧服务仍在运行；请从 PVI 安全停止后重新进入图库。", 409)
            return self._launch_descriptor(existing)
        if self.child is not None and self.child.poll() is None:
            raise PVIError("START_PENDING", "上次启动仍在进行，请稍后重试；不会重复启动后台进程", 409)
        from services.webui.delivery import ready

        if not ready():
            raise PVIError("FRONTEND_BUILD_REQUIRED", "缺少正式前端构建；请先按安装说明完成一次构建", 409)
        with offline(settings):
            from pvi_core.bootstrap.container import maintenance_store

            store = maintenance_store(settings)
            try:
                try:
                    store.check_schema()
                except PVIError as exc:
                    if exc.code == "SCHEMA_MISMATCH":
                        raise PVIError(
                            "SCHEMA_MISMATCH",
                            "这份图库需要更新；请返回默认入口，按提示先备份再更新，不要初始化已有资料",
                            409,
                        ) from exc
                    raise
            finally:
                store.engine.dispose()
        try:
            with socket.socket() as probe:
                probe.bind((settings.api.host, settings.api.port))
        except OSError as exc:
            raise PVIError(
                "PORT_UNAVAILABLE",
                "项目端口已被占用，请关闭占用程序或调整项目配置。",
                409,
            ) from exc
        executable = Path(sys.executable)
        if executable.name.lower() == "pythonw.exe":
            executable = executable.with_name("python.exe")
        self.child = subprocess.Popen(
            [str(executable), "-m", "services.cli.main", "start", "--config", str(Path(config).absolute())],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,  # The CLI session URL must not enter persistent logs.
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = self.core_session(settings)
            if value:
                return self._launch_descriptor(value)
            if self.child.poll() is not None:
                raise PVIError(
                    "START_FAILED",
                    "启动未完成：请检查端口、数据库版本与配置；已有数据可在维护页备份后迁移",
                    409,
                )
            time.sleep(0.2)
        raise PVIError("START_PENDING", "尚未确认启动完成；请刷新状态，不要重复启动或强制结束进程", 409)

    def desktop_session(self, settings, expected_epoch=None):
        session = self.core_session(settings)
        if session:
            status = session["status"]
            digest = hashlib.sha256(settings.model_dump_json().encode()).hexdigest()
            if status["config_digest"] != digest or (
                expected_epoch is not None and status["epoch"] != expected_epoch
            ):
                raise PVIError("RUNTIME_CHANGED", "后台实例或配置已变化，请重新打开桌面。", 409)
        return session

    def request_stop(self, settings, *, expected_epoch=None):
        session = self.desktop_session(settings, expected_epoch)
        if session:
            if session["status"].get("stopping"):
                return {"state": "STOP_REQUESTED"}
            return self._runtime_request(session, "/api/runtime/stop")
        with offline(settings):
            return {"state": "STOPPED"}

    def desktop_activity(self, settings, expected_epoch=None):
        session = self.desktop_session(settings, expected_epoch)
        if session:
            status = session["status"]
            activity = self._runtime_request(session, "/api/runtime/activity", read=True)
            phase = "STOPPING" if status.get("stopping") else "RUNNING"
            return {"state": phase, "worker_online": status["worker_online"], **activity}
        from pvi_core.bootstrap.container import maintenance_store
        from pvi_core.jobs.adapters.repository import SQLJobs

        with offline(settings):
            store = maintenance_store(settings)
            try:
                with store.read() as tx:
                    from pvi_core.bootstrap.container import image_files
                    jobs = SQLJobs(store)
                    jobs.max_pixels = settings.images.max_pixels
                    jobs.ingest_limit = image_files(settings).source_limit("ingest")
                    return {"state": "STOPPED", **jobs.desktop_activity(tx)}
            finally:
                store.engine.dispose()

    def desktop_mcp(self, settings, expected_epoch, action=None):
        session = self.desktop_session(settings, expected_epoch)
        if not session or session["status"].get("stopping") or not expected_epoch:
            raise PVIError("MCP_CONTEXT", "请先重新打开图库。", 409)
        path = "/api/runtime/external-mcp"
        if action is None:
            return self._runtime_request(session, path, read=True)
        return self._runtime_request(session, path, data={"epoch": expected_epoch, "action": action})

    def retry_desktop_job(self, settings, job_id, expected_epoch):
        session = self.desktop_session(settings, expected_epoch)
        if not session or session["status"].get("stopping"):
            raise PVIError("RETRY_CONTEXT", "请先重新打开图库，再重试任务。", 409)
        activity = self._runtime_request(session, "/api/runtime/activity", read=True)
        row = next((job for job in activity["retryable"] if job["job_id"] == job_id), None)
        if not row:
            raise PVIError("JOB_NOT_RETRYABLE", "任务已变化，请刷新。", 409)
        payload = {"desktop_epoch": expected_epoch}
        operation = row.get("operation")
        path = "/api/jobs/" + job_id + "/retry"
        if operation:
            path = "/api/runtime/retry-collection"
            payload["job_id"] = job_id
        return self._runtime_request(session, path, data=payload, key="desktop-retry-" + job_id)


    def stop(self, settings, timeout=45):
        deadline = time.monotonic() + timeout

        def stopped():
            if self.child is not None:
                try:
                    self.child.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired as exc:
                    raise PVIError("STOP_PENDING", "后台已释放锁，但启动进程尚未退出；请稍后刷新", 409) from exc
            return {"state": "STOPPED"}

        if not settings.data_dir.exists():
            if self.child is not None and self.child.poll() is None:
                raise PVIError("RUNTIME_BUSY", "已启动的进程尚未退出，请保留其原配置", 409)
            return {"state": "STOPPED"}
        if not self.probe(settings):
            # Locks distinguish stopped from an inaccessible or still-starting instance.
            with offline(settings):
                pass
            return stopped()
        runtime = settings.data_dir / "runtime"
        with directory_guard(runtime):
            path = runtime / "stop.request"
            if has_link(path):
                raise PVIError("DATA_DIRECTORY_UNSAFE", "停止请求路径异常", 409)
            path.touch()
        while time.monotonic() < deadline:
            try:
                with offline(settings):
                    pass
                return stopped()
            except PVIError as exc:
                if exc.code != "RUNTIME_BUSY":
                    raise
            time.sleep(0.2)
        raise PVIError("STOP_PENDING", "后台进程仍在安全退出；维护尚不可用，请稍后刷新，不会按PID强杀", 409)
