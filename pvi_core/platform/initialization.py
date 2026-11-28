"""Shared bounded admission for CLI initialization and agent diagnostics."""

from itertools import islice

from pvi_core.platform.file_safety import has_link


def is_initializable(data, *, locked=False):
    if has_link(data) or (data.exists() and not data.is_dir()):
        return False
    if not data.exists():
        return True
    names = {"config", "app.lock", "runtime"} if locked else {"config"}
    for entry in islice(data.iterdir(), 4):
        if entry.name not in names or has_link(entry):
            return False
        if entry.name == "config":
            if not entry.is_dir():
                return False
            for n, item in enumerate(entry.iterdir()):
                if n >= 200 or has_link(item) or not item.is_file() or item.suffix.lower() != ".toml":
                    return False
    return True
