"""Offline configuration inspection does not initialize or migrate a database."""

import os
import sqlite3
import tomllib
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import WORKSPACE, Settings
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.platform.initialization import is_initializable


@lru_cache(maxsize=1)
def supported_schemas():
    config = Config()
    config.set_main_option("script_location", str(WORKSPACE / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    return scripts.get_current_head(), {item.revision for item in scripts.walk_revisions()}


def load_agent_settings(config=None):
    chosen = config or os.environ.get("PVI_CONFIG")
    if config is None and chosen:
        chosen = Path(os.path.expandvars(chosen)).expanduser()
    path = Path(chosen).absolute() if chosen else Settings().data_dir / "config/local.toml"
    if not chosen and not path.exists():
        return Settings()
    try:
        if has_link(path) or path.stat().st_size > 256 * 1024 or path.stat().st_nlink != 1:
            raise ValueError("Unsafe config")
        with directory_guard(path.parent):
            value = tomllib.loads(path.read_text(encoding="utf-8"))
        if any(key in value for key in ("build-system", "project", "dependency-groups")):
            raise PVIError(
                "PROJECT_CONFIG_NOT_RUNTIME", "Select a PVI runtime config, not pyproject.toml", 422
            )
        raw_data = value.get("data_dir")
        if raw_data and has_link(Path(os.path.expandvars(str(raw_data))).expanduser().absolute()):
            raise ValueError("Unsafe data directory")
        return Settings.model_validate(value)
    except PVIError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        # Do not echo Pydantic input values (a mistakenly selected file may contain secrets).
        raise PVIError(
            "AGENT_CONFIG_INVALID",
            "Cannot load the runtime configuration; check path, TOML and settings",
            422,
        ) from exc


def inspect_configuration(settings):
    try:
        return _inspect_configuration(settings)
    except (OSError, PVIError) as exc:
        return {
            "data_dir": str(settings.data_dir),
            "api_url": f"http://127.0.0.1:{settings.api.port}",
            "schema": None,
            "expected_schema": None,
            "modules": settings.modules.model_dump(),
            "state": "DATA_PATH_UNSAFE" if isinstance(exc, PVIError) else "DATA_PATH_UNREADABLE",
            "next_actions": ["Check directory access and identity; do not initialize or overwrite"],
        }


def _inspect_configuration(settings):
    data = settings.data_dir
    database = data / "db/pvi.sqlite3"
    head, known = supported_schemas()
    result = {
        "data_dir": str(data),
        "api_url": f"http://127.0.0.1:{settings.api.port}",
        "expected_schema": head,
        "schema": None,
        "state": "NOT_INITIALIZED",
        "modules": settings.modules.model_dump(),
        "next_actions": ["pvi init --config CONFIG"],
    }
    if has_link(database) or (database.exists() and database.stat().st_nlink != 1):
        return result | {
            "state": "DATA_PATH_UNSAFE",
            "next_actions": ["Select an independent local data directory"],
        }
    if not database.is_file():
        if not is_initializable(data):
            return result | {
                "state": "NOT_INITIALIZED_NONEMPTY",
                "next_actions": [
                    "Select a new/empty application directory; do not initialize over these files"
                ],
            }
        return result
    try:
        with directory_guard(database.parent):
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("PRAGMA query_only=ON")
                versions = db.execute("SELECT version_num FROM alembic_version").fetchall()
        if len(versions) != 1:
            raise ValueError("Invalid version records")
        schema = versions[0][0]
        result["schema"] = schema
        if schema == head:
            return result | {"state": "CURRENT", "next_actions": ["pvi start --config CONFIG"]}
        if schema in known:
            return result | {
                "state": "MIGRATION_REQUIRED",
                "next_actions": ["Stop backend, then pvi migrate --config CONFIG (creates backup)"],
            }
        return result | {
            "state": "VERSION_UNSUPPORTED",
            "next_actions": ["Use matching software; do not downgrade"],
        }
    except (sqlite3.DatabaseError, ValueError, OSError):
        return result | {
            "state": "DATABASE_INVALID",
            "next_actions": ["Inspect a validated backup; do not initialize over this data"],
        }
