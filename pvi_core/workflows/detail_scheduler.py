"""Bounded detail work. Only pixel work is shared, never a viewer's authorization."""

from concurrent.futures import Future
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic

from pvi_core.kernel.browse_timing import measure
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError


class PreviewBuild:
    """One speculative or expensive decode. No detached queue of obsolete images."""

    def __init__(self, key, defer_encoding):
        self.key = key
        self.defer_encoding = defer_encoding
        self.superseded = Event()
        self.result = Future()
        self.available = Event()
        self.result_done = Event()
        self.frame = None
        self.renew()

    def renew(self):
        self.expires = monotonic() + 1.25

    def offer(self, frame):
        self.check()
        self.frame = frame
        self.available.set()
        # For ordinary high-resolution images give a newly selected target
        # a chance to preempt optional lossless codec search. Oversized
        # external decodes always finish publishing after delivering a frame.
        if self.defer_encoding:
            self.superseded.wait(0.24)
            self.check()

    def check(self):
        require(not self.superseded.is_set(), "MEDIA_ABANDONED", "已切换图片", 409)
        require(self.available.is_set() or monotonic() < self.expires, "MEDIA_ABANDONED", "已取消不再查看的预览", 409)


class DetailScheduler:
    def __init__(self, slots):
        self.slots = slots
        self.background = BoundedSemaphore(1)
        self.lock = Lock()
        self.active = {}
        self.build = None

    def prepare(self, key, generate, *, foreground=True, defer_encoding=False):
        # One lease for all viewers of this exact recipe. Each poll arrives with
        # a new access check. There is no thread per poll or pending image queue.
        with self.lock:
            previous = self.build
            if (foreground and previous and previous.key != key and not previous.result.done()
                    and previous.defer_encoding and previous.available.is_set()):
                previous.superseded.set()
                # The encoder never takes this lock. Allow its next guard to
                # release the reservation instead of immediately polling 429.
                previous.result_done.wait(0.12)
            job = self.build
            if job and job.result.done():
                self.build = None
                if job.key == key and not job.superseded.is_set() and job.expires > monotonic():
                    job.result.result()
                    return
                job = None
            if job is not None:
                require(job.key == key, "MEDIA_BUSY", status=429)
                job.renew()
            else:
                require(self.background.acquire(timeout=0.10 if foreground else 0), "MEDIA_BUSY", status=429)
                if not self.slots.acquire(False):
                    self.background.release()
                    raise PVIError("MEDIA_BUSY", "正在处理其他预览", 429)
                try:
                    self.build = job = PreviewBuild(key, defer_encoding)
                    Thread(target=self._generate, args=(job, generate), name="fit1600", daemon=False).start()
                except BaseException:
                    self.build = None
                    self.slots.release()
                    self.background.release()
                    raise
        # Keep each proxy hop short even when the raster process needs 90s.
        job.available.wait(timeout=0.35)
        frame = job.frame
        if frame is not None:
            return frame
        if job.result.done():
            job.result.result()
        return None

    def _generate(self, job, generate):
        try:
            generate(job.check, job.offer)
        except PVIError as exc:
            # Keep only the failure code for the next poll, never source bytes or tracebacks.
            job.result.set_exception(PVIError(exc.code, exc.message, exc.status))
        except Exception:
            job.result.set_exception(PVIError("IMAGE_DECODE_FAILED", "预览生成失败", 422))
        else:
            job.result.set_result(None)
        finally:
            job.frame = None
            job.available.set()
            self.slots.release()
            self.background.release()
            job.result_done.set()

    def run(self, key, render, *, prefetch):
        with self.lock:
            flight = self.active.get(key)
            leader = flight is None
            if leader:
                flight = self.active[key] = Future()
        if not leader:
            with measure("joined"):
                return flight.result(), True
        try:
            reserved = False
            try:
                if prefetch:
                    reserved = self.background.acquire(timeout=0.065)
                    require(reserved, "MEDIA_BUSY", status=429)
                with measure("slot"):
                    require(self.slots.acquire(timeout=0.02 if prefetch else 0.12), "MEDIA_BUSY", status=429)
                try:
                    result = render()
                finally:
                    self.slots.release()
            finally:
                if reserved:
                    self.background.release()
            flight.set_result(result)
            return result, False
        except BaseException as exc:
            flight.set_exception(exc)
            raise
        finally:
            with self.lock:
                del self.active[key]
