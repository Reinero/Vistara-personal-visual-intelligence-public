"""Two supervised native PGF decoders for the Web application's lifetime."""

import struct
import subprocess
from contextlib import suppress
from queue import Empty, Queue
from threading import Lock, Timer

TIMEOUT = 3


class ResidentPgfPaused(Exception):
    """The current selection no longer permits a new PGF decode."""


class ResidentPgfDecoders:
    def __init__(self, executable):
        self.executable = executable
        self._idle = Queue()
        self._lock = Lock()
        self._processes = [None, None]
        self._busy = set()
        self._retiring = set()
        self._enabled = True
        self._generation = 0
        self._closed = False
        for index in range(len(self._processes)):
            self._idle.put(index)

    def _start(self):
        return subprocess.Popen(
            [str(self.executable), "--resident"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    @staticmethod
    def _kill(process):
        with suppress(OSError):
            process.kill()

    @classmethod
    def _reap(cls, process):
        cls._kill(process)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=TIMEOUT)
        for pipe in (process.stdin, process.stdout):
            with suppress(OSError):
                pipe.close()

    def _discard(self, index):
        process = self._processes[index]
        if process is not None:
            self._reap(process)
            self._processes[index] = None

    def set_enabled(self, enabled):
        with self._lock:
            if self._closed or enabled == self._enabled:
                return
            self._enabled = enabled
            if not enabled:
                self._generation += 1
                self._retiring.update(self._busy)
                for index in range(len(self._processes)):
                    if index not in self._busy:
                        self._discard(index)

    def warm(self):
        with self._lock:
            if self._enabled and not self._closed:
                for index, existing in enumerate(self._processes):
                    if existing is None:
                        with suppress(OSError):
                            self._processes[index] = self._start()

    def decode(self, blob, dimensions):
        with self._lock:
            if not self._enabled or self._closed:
                raise ResidentPgfPaused
            generation = self._generation
        try:
            index = self._idle.get(timeout=TIMEOUT)
        except Empty as exc:
            raise TimeoutError("PGF decoder pool is busy") from exc
        try:
            with self._lock:
                if not self._enabled or self._closed or generation != self._generation:
                    raise ResidentPgfPaused
                process = self._processes[index]
                if process is None:
                    process = self._processes[index] = self._start()
                self._busy.add(index)
            timer = Timer(TIMEOUT, self._kill, (process,))
            timer.daemon = True
            timer.start()
            failed = False
            try:
                process.stdin.write(struct.pack("<I", len(blob)) + blob)
                process.stdin.flush()
                header = process.stdout.read(8)
                if len(header) != 8 or struct.unpack("<II", header) != dimensions:
                    raise OSError("Invalid resident PGF decoder frame")
                size = dimensions[0] * dimensions[1] * 4
                pixels = process.stdout.read(size)
                if len(pixels) != size:
                    raise OSError("Incomplete resident PGF decoder frame")
                return header + pixels
            except OSError:
                failed = True
                raise
            finally:
                timer.cancel()
                timer.join()
                with self._lock:
                    self._busy.remove(index)
                    if failed or self._closed or index in self._retiring:
                        self._discard(index)
                    self._retiring.discard(index)
        finally:
            self._idle.put(index)

    def close(self):
        with self._lock:
            self._closed = True
            processes = tuple(self._processes)
        for process in processes:
            if process is not None:
                self._kill(process)
        # A request owns its pipes until its exchange or timeout has finished.
        for _ in processes:
            self._idle.get()
        with self._lock:
            for index in range(len(processes)):
                self._discard(index)
        for index in range(len(processes)):
            self._idle.put(index)
