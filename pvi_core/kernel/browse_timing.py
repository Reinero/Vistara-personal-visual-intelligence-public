"""Request-local counters for the desktop Server-Timing header. Durations overlap."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

_current = ContextVar("browse_timings", default=None)


@contextmanager
def capture():
    values = {}
    token = _current.set(values)
    try:
        yield values
    finally:
        _current.reset(token)


def elapsed(key, started):
    values = _current.get()
    if values is not None:
        values[key] = values.get(key, 0) + (perf_counter() - started) * 1000


@contextmanager
def measure(key):
    started = perf_counter()
    try:
        yield
    finally:
        elapsed(key, started)
