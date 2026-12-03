"""Identify the code that a launcher or running Core actually loaded."""
import subprocess
from functools import cache
from pathlib import Path


def source_identity(*, include_dirty=True):
    root = Path(__file__).resolve().parents[2]
    result = {"directory": str(root), "commit": None, "dirty": None}
    if (root / ".git").exists():
        try:
            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], text=True, encoding="utf-8",
                    errors="replace", stderr=subprocess.DEVNULL, timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                ).strip()

            result["commit"] = git("rev-parse", "HEAD")
            if include_dirty:
                result["dirty"] = bool(git("status", "--porcelain"))
        except (OSError, subprocess.SubprocessError):
            pass
    return result


@cache
def loaded_source_identity():
    return source_identity()


def same_source(previous):
    current = source_identity(include_dirty=False)
    previous = previous or {}
    return all(previous.get(field) == current[field] for field in ("directory", "commit"))
