"""One transient, bounded PSD browsing process across local projects."""

import base64
import json
import os
import subprocess
import sys
import sysconfig
from collections import deque
from pathlib import Path
from queue import Empty, Full, Queue
from tempfile import gettempdir
from threading import Lock, RLock, Thread, Timer
from time import monotonic

from filelock import FileLock, Timeout

from pvi_core.assets.adapters.psd_layers import FRAME_BYTES, MEMORY_BYTES
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link
from pvi_core.platform.process_owner import WindowsOwner

ROOT = Path(__file__).resolve().parents[3]
SOURCE_BYTES = 256 * 1024**2
LEASE = 100


class _Session:
    def __init__(self, identity, asset_id, lease):
        self.identity, self.asset_id, self.lease = identity, asset_id, lease
        self.process = self.owner = self.timer = None
        self.last_seen = monotonic()
        self.requests = Lock()
        self.replies = Queue(maxsize=2)

    def start(self):
        site = sysconfig.get_path("purelib")
        command = (
            f"import sys; sys.path[:0]={[str(ROOT), site]!r}; "
            "from pvi_core.assets.adapters.psd_layers import main; main()"
        )
        self.process = subprocess.Popen(
            [sys._base_executable, "-I", "-B", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"},
        )
        if os.name == "nt":
            self.owner = WindowsOwner(self.process, memory_limit=MEMORY_BYTES)
        Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while line := self.process.stdout.readline(FRAME_BYTES + 2):
                if len(line) > FRAME_BYTES + 1 or not line.endswith(b"\n"):
                    break
                self.replies.put_nowait(line)
        except (OSError, ValueError, Full):
            pass
        finally:
            try:
                self.replies.put_nowait(None)
            except Full:
                pass

    def exchange(self, body, timeout):
        message = json.dumps(body, separators=(",", ":")).encode() + b"\n"
        self.process.stdin.write(message)
        self.process.stdin.flush()
        line = self.replies.get(timeout=timeout)
        if line is None:
            raise OSError("PSD renderer exited")
        return json.loads(line)

    def stop(self):
        if self.timer:
            self.timer.cancel()
        try:
            if self.process:
                if self.owner:
                    self.owner.close()
                if self.process.poll() is None:
                    self.process.kill()
                self.process.wait()
                self.process.stdin.close()
                self.process.stdout.close()
        finally:
            self.lease.release()


class PsdPreview:
    def __init__(self, container):
        self.container = container
        self.lock = RLock()
        self.current = None
        self.closed = deque(maxlen=32)

    def _binding(self, asset_id):
        with self.container.store.read() as tx:
            asset = self.container.assets.detail(tx, asset_id)
        files = [f for f in asset["files"] if f["enabled"] and f["status"] == "AVAILABLE"]
        if asset["hidden"] or not files:
            raise PVIError("ASSET_NOT_FOUND", "图片不在当前图库。", 404)
        if asset["format"] != "PSD":
            raise PVIError("PSD_PREVIEW_FORMAT", "交互预览只适用于 PSD 图片。", 422)
        return asset, files

    def _schedule(self, session, after):
        session.timer = Timer(after, self._expire, args=(session,))
        session.timer.daemon = True
        session.timer.start()

    def _expire(self, session):
        with self.lock:
            if self.current is session:
                remaining = LEASE - (monotonic() - session.last_seen)
                if remaining <= 0:
                    self.close(session.identity)
                else:
                    self._schedule(session, remaining)

    def _find(self, identity):
        with self.lock:
            if self.current and self.current.process.poll() is not None:
                self.close(self.current.identity)
            if not self.current or self.current.identity != identity:
                raise PVIError("PSD_PREVIEW_EXPIRED", "预览会话已关闭。可从右键菜单重新打开。", 410)
            self.current.last_seen = monotonic()
            return self.current

    def _exchange(self, session, body, timeout):
        try:
            response = session.exchange(body, timeout)
        except (Empty, OSError, ValueError) as exc:
            self.close(session.identity)
            raise PVIError(
                "PSD_PREVIEW_LIMIT", "图层预览超过时间或资源限制。可继续查看原始合成图。", 422
            ) from exc
        if "error" in response:
            code, message, status = response["error"]
            raise PVIError(code, message, status)
        return response

    def open(self, identity, asset_id):
        asset, files = self._binding(asset_id)
        limit = min(SOURCE_BYTES, self.container.assets.files.source_limit("preview"))
        readable = [f for f in files if Path(f["normalized_path"]).is_file()]
        if not readable:
            raise PVIError("ASSET_FILE_MISSING", "PSD 原文件当前不可读取。", 404)
        picked = next((f for f in readable if f["size"] <= limit), None)
        if not picked:
            raise PVIError("PSD_PREVIEW_LIMIT", "此 PSD 超过交互预览的文件大小上限。可继续查看原始合成图。", 422)
        lock_path = Path(gettempdir()) / "vistara-pvi-psd-preview-v1.lock"
        if has_link(lock_path):
            raise PVIError("PSD_PREVIEW_UNAVAILABLE", "PSD 预览锁路径不可用。", 503)
        with self.lock:
            if identity in self.closed:
                raise PVIError("PSD_PREVIEW_EXPIRED", "预览会话已关闭。可从右键菜单重新打开。", 410)
            if self.current and self.current.process.poll() is not None:
                self.close(self.current.identity)
            if self.current:
                raise PVIError("PSD_PREVIEW_BUSY", "已有一个 PSD 交互预览，请先关闭它。", 409)
            lease = FileLock(str(lock_path), thread_local=False)
            try:
                lease.acquire(timeout=0)
            except Timeout as exc:
                raise PVIError("PSD_PREVIEW_BUSY", "已有一个 PSD 交互预览，请先关闭它。", 409) from exc
            session = _Session(identity, asset_id, lease)
            self.current = session
            session.requests.acquire()
            try:
                session.start()
                self._schedule(session, LEASE)
            except OSError as exc:
                self.close(identity)
                raise PVIError("PSD_PREVIEW_UNAVAILABLE", "无法启动 PSD 图层预览组件。", 503) from exc
        try:
            tree = self._exchange(session, {"action": "open", "path": picked["normalized_path"], "root": picked["root"],
                                            "sha256": asset["sha256"], "data": str(self.container.settings.data_dir),
                                            "limit": limit}, 35)
            self._validate_current(session)
            return tree | {"name": asset["display_name"]}
        except BaseException:
            self.close(identity)
            raise
        finally:
            session.requests.release()

    def _validate_current(self, session):
        with self.lock:
            if self.current is not session:
                raise PVIError("PSD_PREVIEW_EXPIRED", "预览会话已关闭。可从右键菜单重新打开。", 410)
        try:
            self._binding(session.asset_id)
        except PVIError:
            self.close(session.identity)
            raise

    def render(self, identity, visibility=None, solo=None, opacity=None, *, original=False, viewport=None):
        session = self._find(identity)
        self._validate_current(session)
        if not session.requests.acquire(blocking=False):
            raise PVIError("PSD_PREVIEW_RENDERING", "正在生成上一张预览，请稍后。", 409)
        try:
            request = {"action": "original" if original else "render", "visibility": visibility or {},
                       "solo": solo, "opacity": opacity or {}, "viewport": viewport}
            result = self._exchange(session, request, 30)
            self._validate_current(session)
            return base64.b64decode(result["image"], validate=True)
        finally:
            session.requests.release()

    def touch(self, identity):
        self._find(identity)

    def close(self, identity=None):
        with self.lock:
            session = self.current
            if identity is not None:
                self.closed.append(identity)
            if session and (identity is None or identity == session.identity):
                try:
                    session.stop()
                finally:
                    self.current = None
