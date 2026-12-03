"""Per-library digiKam settings used by the API and ingestion worker."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic

from sqlalchemy import text

from pvi_core.assets.adapters.digikam_decoder_pool import ResidentPgfDecoders
from pvi_core.assets.adapters.digikam_thumbnails import DigiKamThumbnails
from pvi_core.kernel.types import PVIError, uid

_SETTING = "digikam_thumbnails"
_DATABASE = "thumbnails-digikam.db"


def detect_digikam(*, catalog=False):
    filename = "digikam4.db" if catalog else _DATABASE
    roots = [Path(os.environ[name]) for name in ("LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME") if os.environ.get(name)]
    for directory in dict.fromkeys([*roots, Path.home() / ".config"]):
        rc = directory / "digikamrc"
        try:
            with rc.open("rb") as file:
                contents = file.read(1024 * 1024 + 1)
            if len(contents) > 1024 * 1024:
                continue
            settings = {}
            section = ""
            for line in contents.decode("utf-8-sig").splitlines():
                if line.startswith("["):
                    section = line.strip()
                elif section == "[Database Settings]":
                    key, sep, value = line.partition("=")
                    if sep:
                        settings[key.strip()] = value.strip()
            if not settings:
                continue
            if settings.get("Database Type", "").upper() not in {"", "QSQLITE", "SQLITE", "SQLITE3"}:
                return None, "unsupported"
            location = (None if catalog else settings.get("Database Name Thumbnails")) or settings.get("Database Name")
            if location:
                candidate = Path(os.path.expandvars(location)).expanduser()
                if candidate.is_absolute() and not candidate.as_posix().startswith("//"):
                    if candidate.is_dir() or location.endswith(("/", chr(92))):
                        candidate /= filename
                    return candidate, "config"
        except (OSError, UnicodeError, ValueError):
            continue
    default = Path.home() / "Pictures" / filename
    return (default, "default") if default.is_file() else (None, "missing")


def local_database(value):
    try:
        path = Path(value)
        if not path.is_absolute() or path.as_posix().startswith("//"):
            raise ValueError
        path = path.resolve(strict=True)
        if path.as_posix().startswith("//") or not path.is_file():
            raise ValueError
        with path.open("rb") as file:
            if file.read(16) != b"SQLite format 3\x00":
                raise ValueError
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            types = db.execute(
                "SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN ('Thumbnails','UniqueHashes')"
            ).fetchone()[0]
            if types != 2:
                raise ValueError
            db.execute("SELECT id, modificationDate, orientationHint, data FROM Thumbnails LIMIT 0")
            db.execute("SELECT uniqueHash, fileSize, thumbId FROM UniqueHashes LIMIT 0")
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return None
    return path


class DigiKamSettings:
    def __init__(self, store, config):
        self.store = store
        self.config = config
        self.decoder = (
            Path(config.pgf_decoder) if config.pgf_decoder
            else Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI" / "tools" / "digikam-pgf-decode.exe"
        )
        self.lock = Lock()
        self.slots = BoundedSemaphore(2)
        self.cached_until = 0.0
        self.cached_source = None
        self.resident = None

    def _saved(self, tx):
        value = tx.connection.execute(text("SELECT value FROM app_state WHERE name=:name"), {"name": _SETTING}).scalar()
        if value is not None:
            try:
                data = json.loads(value)
                if isinstance(data, dict):
                    return data
            except ValueError:
                pass
            return {}
        return {"enabled": bool(self.config.thumbnail_database), "thumbnail_database": self.config.thumbnail_database}

    def selection(self, tx):
        try:
            saved = self._saved(tx)
            enabled, database = saved["enabled"], saved["thumbnail_database"]
            if isinstance(enabled, bool) and isinstance(database, str):
                return enabled, database
        except (ValueError, TypeError, KeyError):
            pass
        return False, ""

    def reuse_selection(self, tx):
        enabled, database = self.selection(tx)
        if not enabled or not database:
            return None
        return {"database": database, "generation": self._saved(tx).get("generation", "initial")}

    def describe(self, tx):
        enabled, database = self.selection(tx)
        return {
            "enabled": enabled,
            "thumbnail_database": database,
            "database_ready": bool(database and local_database(database)),
            "decoder_available": self.decoder.is_file(),
        }

    def detect(self):
        candidate, source = detect_digikam()
        return {
            "thumbnail_database": str(candidate) if candidate else "",
            "database_ready": bool(candidate and local_database(candidate)),
            "source": source,
        }

    def catalog_database(self, thumbnails):
        sibling = Path(thumbnails).with_name("digikam4.db")
        if sibling.is_file():
            return sibling
        detected, _ = detect_digikam(catalog=True)
        if detected and detected.is_file():
            return detected
        raise PVIError("DIGIKAM_CATALOG_UNAVAILABLE", "未找到 digiKam 扫描清单。", 409)

    def validate(self, enabled, value):
        value = value.strip()
        if enabled:
            path = local_database(value)
            if path is None:
                raise PVIError("DIGIKAM_DATABASE_INVALID", "请选择可读取的本地 digiKam SQLite 缩略图库。", 422)
            if not self.decoder.is_file():
                raise PVIError("DIGIKAM_DECODER_MISSING", "未找到 digiKam PGF 解码器。", 409)
            value = str(path)
        return value

    def save(self, tx, enabled, database):
        previous = self._saved(tx)
        generation = (previous.get("generation", "initial") if self.selection(tx) == (enabled, database) else uid())
        tx.connection.execute(
            text("INSERT INTO app_state(name,value) VALUES(:name,:value) "
                 "ON CONFLICT(name) DO UPDATE SET value=excluded.value"),
            {"name": _SETTING, "value": json.dumps({"enabled": enabled, "thumbnail_database": database,
                                                    "generation": generation})},
        )

    def start_web_decoders(self):
        executable = self.decoder.with_name(self.decoder.stem + "-resident" + self.decoder.suffix)
        if not executable.is_file():
            return
        self.resident = ResidentPgfDecoders(executable)
        self.cached_source = None
        self.cached_until = 0
        with self.store.read() as tx:
            enabled, _ = self.selection(tx)
        self.resident.set_enabled(enabled)
        if enabled:
            self.resident.warm()

    def stop_web_decoders(self):
        if self.resident is not None:
            self.resident.close()
            self.resident = None
            self.cached_source = None
            self.cached_until = 0

    def _refresh_adapter(self):
        with self.store.read() as tx:
            enabled, database = self.selection(tx)
        path = Path(database) if enabled and database else None
        available = path is not None and path.is_absolute()
        if self.resident is not None:
            self.resident.set_enabled(available)
        if not available:
            self.cached_source = None
        elif self.cached_source is None or self.cached_source.database != path:
            self.cached_source = DigiKamThumbnails(path, self.decoder, slots=self.slots, resident=self.resident)
        self.cached_until = monotonic() + 0.5

    def refresh_adapter(self):
        with self.lock:
            self._refresh_adapter()

    def adapter(self):
        with self.lock:
            if monotonic() >= self.cached_until:
                self._refresh_adapter()
            return self.cached_source
