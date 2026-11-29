"""Ordinary entry workflow: discover, inspect, confirm upgrade, then open a library.

Discovery and inspection never initialize, migrate, register or launch anything.
Only explicit create/open actions write, and the last-successful pointer advances
after the authenticated runtime has actually started.
"""

import hashlib
import json
import os
import sqlite3
import threading
import time
import tomllib
from contextlib import closing
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from alembic.config import Config
from alembic.script import ScriptDirectory

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.config import WORKSPACE, Settings
from pvi_core.platform.file_safety import directory_guard, has_link
from services.desktop import maintenance
from services.desktop.runtime_controller import (
    RuntimeController,
    initialize,
    offline,
    remember_profile,
    write_profile,
)

MAX_PROFILE_BYTES = 256 * 1024
MAX_CANDIDATES = 20
MAX_DIRECTORY_ENTRIES = 200


@lru_cache(maxsize=1)
def _schemas():
    config = Config()
    config.set_main_option("script_location", str(WORKSPACE / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    return scripts.get_current_head(), frozenset(row.revision for row in scripts.walk_revisions())


def _path(value):
    path = Path(os.path.expandvars(str(value))).expanduser().absolute()
    require(not has_link(path), "ENTRY_PATH_UNSAFE", "请选择没有链接或重解析点的本地目录", 422)
    return path.resolve()


def _small_file(path, limit):
    require(path.is_file(), "ENTRY_FILE_MISSING", "所选文件已不存在，请重新选择", 404)
    require(not has_link(path), "ENTRY_PATH_UNSAFE", "所选文件不能是链接", 422)
    with directory_guard(path.parent), path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            info.st_nlink == 1 and info.st_size <= limit,
            "ENTRY_FILE_INVALID",
            "配置文件过大或文件身份异常",
            422,
        )
        raw = stream.read(limit + 1)
        after = path.stat()
        require(
            len(raw) <= limit
            and not has_link(path)
            and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns),
            "ENTRY_CONTEXT_CHANGED",
            "文件在读取时发生变化，请重新选择",
        )
    return raw


def _profile(path):
    path = _path(path)
    raw = _small_file(path, MAX_PROFILE_BYTES)
    try:
        value = tomllib.loads(raw.decode("utf-8"))
        if path.name.lower() == "pyproject.toml" or any(
            k in value for k in ("build-system", "project", "dependency-groups")
        ):
            raise PVIError(
                "PROJECT_CONFIG_NOT_RUNTIME",
                "这是项目依赖文件，不是图库运行配置。请选择已有图库的数据目录，或原来的运行配置文件。",
                422,
            )
        require(
            isinstance(value.get("data_dir"), str) and bool(value["data_dir"].strip()),
            "ENTRY_CONFIG_MISSING_LOCATION",
            "这份文件没有明确的图库数据位置，不能据此识别旧图库。请选择原运行配置或已有图库的数据目录。",
            422,
        )
        if "data_dir" in value:
            _path(value["data_dir"])
        settings = Settings.model_validate(value)
    except PVIError:
        raise
    except (ValueError, TypeError, UnicodeError) as exc:
        raise PVIError(
            "ENTRY_CONFIG_INVALID",
            "这不是有效的PVI运行配置。可以改为选择已有图库的数据目录，无需修改项目配置。",
            422,
        ) from exc
    return settings, hashlib.sha256(raw).hexdigest()


def load_runtime_config(path):
    """Friendly config validation for advanced UI; does not require an initialized DB."""
    return _profile(path)[0]


def _tomls(folder):
    if not folder.is_dir():
        return []
    require(not has_link(folder), "ENTRY_PATH_UNSAFE", "配置候选目录不能是链接", 422)
    values = []
    with directory_guard(folder), os.scandir(folder) as entries:
        for index, row in enumerate(entries):
            require(
                index < MAX_DIRECTORY_ENTRIES,
                "CONFIG_DISCOVERY_LIMIT",
                "附近文件较多，请直接选择原运行配置",
                409,
            )
            if row.name.lower().endswith(".toml") and row.is_file(follow_symlinks=False):
                values.append(Path(row.path))
                require(
                    len(values) <= MAX_CANDIDATES,
                    "CONFIG_DISCOVERY_LIMIT",
                    "配置候选较多，请明确选择一个运行配置",
                    409,
                )
    return sorted(values, key=lambda p: p.name.casefold())


@dataclass(frozen=True)
class Entry:
    settings: Settings
    source_config: Path | None = None
    source_digest: str | None = None
    requires_basic_confirmation: bool = False
    new_library_id: str | None = None
    config_origin: str = "EXPLICIT_PROFILE"

    @property
    def data_dir(self):
        return self.settings.data_dir


class Onboarding:
    def __init__(self, preferences=None, runtime=None):
        self.preferences = _path(
            preferences or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI-launcher"
        )
        self.runtime = runtime or RuntimeController()
        self._action = threading.Lock()

    def select(self, value):
        path = _path(value)
        if path.is_file():
            settings, digest = _profile(path)
            entry = Entry(settings.model_copy(deep=True), path, digest)
            self.inspect(entry, count_assets=False)
            return entry
        require(
            (path / "db/pvi.sqlite3").is_file(),
            "NOT_A_PVI_LIBRARY",
            "这里没有PVI图库记录。若这是原始图片文件夹，请选择“新建图库”；已有图库请选择保存整理记录的数据目录。",
            422,
        )
        matches = []
        for folder in (path / "config", path, path.parent):
            for config in _tomls(folder):
                try:
                    settings, digest = _profile(config)
                except PVIError:
                    continue
                if settings.data_dir == path:
                    matches.append(
                        Entry(settings.model_copy(deep=True), config, digest, config_origin="NEARBY_PROFILE")
                    )
        unique = {}
        for row in matches:
            unique.setdefault(checksum(row.settings.model_dump(mode="json")), row)
        if len(unique) > 1:
            raise PVIError(
                "CONFIG_AMBIGUOUS",
                "找到多个关联配置，请根据图库名称、位置和运行设置明确选择，不会自动取第一个。",
                409,
                config_paths=sorted(str(row.source_config) for row in unique.values()),
            )
        if unique:
            entry = next(iter(unique.values()))
        else:
            # This is an explicit safe mode, never represented as the user's old
            # model/processing configuration. GUI must obtain confirm_basic.
            settings = Settings(
                data_dir=path,
                modules={
                    "taxonomy": True,
                    "collections": True,
                    "vision_tagger": False,
                    "evaluation_annotation": False,
                    "evaluation_compute": False,
                },
            )
            entry = Entry(settings, requires_basic_confirmation=True, config_origin="BASIC_READONLY")
        self.inspect(entry, count_assets=False)
        return entry

    def inspect(self, entry, *, count_assets=True):
        require(isinstance(entry, Entry), "ENTRY_INVALID", "请重新选择图库", 422)
        settings = entry.settings
        data = _path(settings.data_dir)
        database = data / "db/pvi.sqlite3"
        require(
            database.is_file() and not has_link(database),
            "NOT_A_PVI_LIBRARY",
            "未找到可用的PVI图库记录；不会自动初始化或覆盖此目录。",
            422,
        )
        if entry.source_config:
            current, digest = _profile(entry.source_config)
            require(
                digest == entry.source_digest and current == settings,
                "ENTRY_CONTEXT_CHANGED",
                "原运行配置已变化，请重新选择并核对。",
            )
        head, known = _schemas()
        try:
            info = database.stat()
            require(info.st_nlink == 1, "ENTRY_PATH_UNSAFE", "数据库不能是硬链接", 422)
            with (
                directory_guard(database.parent),
                closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db,
            ):
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                deadline = time.monotonic() + 5
                db.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
                versions = db.execute("SELECT version_num FROM alembic_version").fetchall()
                require(len(versions) == 1, "ENTRY_DATABASE_INVALID", "图库版本记录不完整，请先校验备份", 409)
                schema = versions[0][0]
                require(
                    schema in known,
                    "ENTRY_VERSION_UNSUPPORTED",
                    "该图库来自未支持的版本，请使用匹配的软件；不会降级或覆盖",
                    409,
                )
                owner = db.execute("SELECT value FROM app_state WHERE name='local_user_id'").fetchone()
                require(
                    owner and isinstance(owner[0], str) and owner[0],
                    "ENTRY_DATABASE_INVALID",
                    "图库身份记录不完整",
                    409,
                )
                library_columns = {row[1] for row in db.execute("PRAGMA table_info(libraries)")}
                active_roots = " WHERE retired_at IS NULL" if "retired_at" in library_columns else ""
                rows = [
                    dict(row)
                    for row in db.execute(
                        "SELECT library_id,display_name,root,enabled,revision FROM libraries"
                        + active_roots + " ORDER BY library_id"
                    )
                ]
                count = None
                if count_assets:
                    asset_columns = {row[1] for row in db.execute("PRAGMA table_info(assets)")}
                    active_assets = " WHERE retired_at IS NULL" if "retired_at" in asset_columns else ""
                    count = db.execute("SELECT count(*) FROM assets" + active_assets).fetchone()[0]
                else:
                    db.execute("SELECT 1 FROM assets LIMIT 1").fetchone()
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                sources = (
                    [
                        dict(row)
                        for row in db.execute(
                            "SELECT source_id,display_name,state FROM tag_model_sources ORDER BY source_id"
                        )
                    ]
                    if "tag_model_sources" in tables
                    else []
                )
                catalog = db.execute("SELECT value FROM revisions WHERE name='catalog'").fetchone()
                model_count = (
                    db.execute("SELECT count(*) FROM tagger_manifests").fetchone()[0]
                    if "tagger_manifests" in tables
                    else 0
                )
                pending_jobs = db.execute(
                    "SELECT count(*) FROM jobs WHERE state IN ('QUEUED','RUNNING')"
                ).fetchone()[0]
                after = database.stat()
                require(
                    (info.st_dev, info.st_ino) == (after.st_dev, after.st_ino),
                    "ENTRY_CONTEXT_CHANGED",
                    "图库在读取时被替换，请重新选择",
                    409,
                )
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                raise PVIError("ENTRY_INSPECTION_TIMEOUT", "图库核验超过本次时限，请稍后重试。", 503) from exc
            raise PVIError(
                "ENTRY_DATABASE_INVALID", "无法读取图库记录，请检查目录或使用完整备份恢复；原数据未修改", 409
            ) from exc
        identity = checksum(
            {
                "settings": settings.model_dump(mode="json"),
                "schema": schema,
                "owner": owner[0],
                "libraries": rows,
                "catalog": catalog[0] if catalog else 0,
                "file": [info.st_dev, info.st_ino],
                "source_digest": entry.source_digest,
            }
        )
        return {
            "state": "READY" if schema == head else "NEEDS_UPGRADE",
            "identity": identity,
            "schema": schema,
            "current_schema": head,
            "data_dir": str(data),
            "store_id": owner[0],
            "library_count": len(rows),
            "asset_count": count,
            "libraries": [
                {
                    "library_id": r["library_id"],
                    "name": r["display_name"],
                    "root": r["root"],
                    "enabled": bool(r["enabled"]),
                }
                for r in rows
            ],
            "sources": [
                {"source_id": r["source_id"], "name": r["display_name"], "state": r["state"]} for r in sources
            ],
            "model_count": model_count,
            "requires_basic_confirmation": entry.requires_basic_confirmation,
            "pending_jobs": pending_jobs,
            "port": settings.api.port,
            "modules": settings.modules.model_dump(),
            "config_origin": entry.config_origin,
            "config_path": str(entry.source_config) if entry.source_config else None,
        }

    def discover(self):
        candidates, issues, seen = [], [], set()

        def add(value, last=False):
            try:
                entry = self.select(value)
                key = checksum(entry.settings.model_dump(mode="json"))
                if key in seen:
                    return
                seen.add(key)
                candidates.append({"entry": entry, "inspection": self.inspect(entry), "is_last": last})
            except (OSError, PVIError, ValueError) as exc:
                issues.append(
                    {
                        "path": str(value),
                        "code": getattr(exc, "code", "ENTRY_UNREADABLE"),
                        "message": getattr(exc, "message", "上次图库暂时不可用，请重新选择；没有创建替代库"),
                    }
                )

        pointer = self.preferences / "last-profile.json"
        if pointer.exists():
            try:
                value = json.loads(_small_file(pointer, 8192))
                require(
                    isinstance(value, dict) and isinstance(value.get("config"), str),
                    "ENTRY_POINTER_INVALID",
                    "上次打开记录损坏，请重新选择图库",
                    409,
                )
                add(value["config"], value.get("opened") is True)
            except (OSError, ValueError, PVIError) as exc:
                issues.append(
                    {
                        "path": str(pointer),
                        "code": getattr(exc, "code", "ENTRY_POINTER_INVALID"),
                        "message": "无法读取上次打开记录，请重新选择图库；未创建替代库",
                    }
                )
        try:
            for profile in _tomls(self.preferences / "profiles"):
                add(profile)
        except PVIError as exc:
            issues.append(
                {"path": str(self.preferences / "profiles"), "code": exc.code, "message": exc.message}
            )
        default = Settings().data_dir
        if (default / "db/pvi.sqlite3").is_file():
            add(default / "config/local.toml" if (default / "config/local.toml").is_file() else default)
        return {"candidates": candidates, "issues": issues}

    def _check(self, entry, expected):
        state = self.inspect(entry, count_assets=False)
        require(
            state["identity"] == expected,
            "ENTRY_CONTEXT_CHANGED",
            "图库或配置在确认后发生变化，请重新核对",
            409,
        )
        return state

    def open(self, entry, expected_identity, *, confirm_upgrade=False, confirm_basic=False, progress=None):
        require(self._action.acquire(blocking=False), "ENTRY_BUSY", "当前打开操作尚未结束，请等待结果", 409)
        backup = None
        announce = progress or (lambda phase, label: None)
        try:
            state = self._check(entry, expected_identity)
            require(
                not entry.requires_basic_confirmation or confirm_basic,
                "BASIC_MODE_CONFIRMATION_REQUIRED",
                "未找到原运行配置。请明确选择仅浏览已有数据，或选择原配置以保留模型设置。",
                409,
            )
            require(
                not entry.requires_basic_confirmation or state["pending_jobs"] == 0,
                "ENTRY_CONFIG_REQUIRED",
                "这份图库还有未完成任务。请选择原运行配置后继续，基础浏览不会按猜测配置续跑旧任务。",
                409,
            )
            profile = (
                self.preferences / "profiles" / (checksum(entry.settings.model_dump(mode="json")) + ".toml")
            )
            pointer = self.preferences / "last-profile.json"
            roots = [Path(row["root"]).resolve() for row in state["libraries"]]
            require(
                all(
                    not self.preferences.is_relative_to(root) and not root.is_relative_to(self.preferences)
                    for root in roots
                ),
                "ENTRY_PROFILE_OVERLAP",
                "桌面配置位置与原图库重叠，请选择独立的应用配置位置",
                409,
            )
            require(
                not has_link(profile)
                and not has_link(pointer)
                and (not self.preferences.exists() or self.preferences.is_dir())
                and (not profile.parent.exists() or profile.parent.is_dir()),
                "ENTRY_PROFILE_INVALID",
                "应用配置保存位置不可用，请修复后再打开；图库未更新",
                409,
            )
            require(
                (not profile.exists() or profile.is_file())
                and (not pointer.exists() or (pointer.is_file() and pointer.stat().st_nlink == 1)),
                "ENTRY_PROFILE_INVALID",
                "应用打开记录的保存位置异常，请修复后再打开；图库未更新",
                409,
            )
            if state["state"] == "NEEDS_UPGRADE":
                require(
                    confirm_upgrade,
                    "UPGRADE_CONFIRMATION_REQUIRED",
                    "此图库需要更新。确认后先创建并校验独立备份，再更新记录；不会重新打标或修改原图。",
                    409,
                )
                destination = entry.data_dir.parent / (
                    "PVI-backup-before-update-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uid()[:8]
                )
                announce("UPGRADING", "正在备份并校验原图库，然后更新整理记录…")
                try:
                    result = maintenance.migrate(
                        entry.settings, destination, preflight=lambda: self._check(entry, expected_identity)
                    )
                except PVIError as exc:
                    if exc.code == "DATABASE_MIGRATION_FAILED":
                        raise PVIError(exc.code, exc.message, exc.status, backup=str(destination)) from exc
                    raise
                backup = result["backup"]
            announce("STARTING", "正在打开图库…")
            write_profile(entry.settings, profile)
            result = self.runtime.start(profile)
            require(
                isinstance(result, dict) and isinstance(result.get("url"), str),
                "ENTRY_RUNTIME_INVALID",
                "未确认正确的本机会话，打开记录未更新",
                409,
            )
            parts = urlsplit(result["url"])
            require(
                parts.scheme == "http"
                and parts.hostname == "127.0.0.1"
                and parts.port == entry.settings.api.port
                and parts.path == "/session"
                and not parts.username and not parts.password
                and not parts.query
                and parts.fragment.startswith("ticket="),
                "ENTRY_RUNTIME_INVALID",
                "未确认正确的本机会话，打开记录未更新",
                409,
            )
            url = urlunsplit((parts.scheme, parts.netloc, "/session", "", parts.fragment))
            remember_profile(self.preferences, profile, opened=True)
            updated = replace(
                entry,
                source_config=profile,
                source_digest=hashlib.sha256(_small_file(profile, MAX_PROFILE_BYTES)).hexdigest(),
                requires_basic_confirmation=False,
            )
            announce("OPENED", "图库已打开")
            return {**result, "url": url, "entry": updated, "backup": backup}
        except PVIError as exc:
            if backup and not exc.details.get("backup"):
                raise PVIError(
                    exc.code,
                    exc.message + f"；升级前备份保留于 {backup}",
                    exc.status,
                    **(exc.details | {"backup": backup}),
                ) from exc
            raise
        except OSError as exc:
            message = "无法完成打开操作，请检查应用配置目录和磁盘可用空间。"
            if backup:
                message += f"升级前备份保留于 {backup}。"
            raise PVIError("ENTRY_OPEN_FAILED", message, 409, backup=backup) from exc
        finally:
            self._action.release()

    def create(self, source_root, *, data_dir=None, progress=None):
        require(self._action.acquire(blocking=False), "ENTRY_BUSY", "当前操作尚未结束，请等待结果", 409)
        announce = progress or (lambda phase, label: None)
        try:
            from pvi_core.bootstrap.container import build, image_files

            settings = Settings(
                data_dir=_path(data_dir or Settings().data_dir),
                modules={
                    "taxonomy": True,
                    "collections": True,
                    "vision_tagger": False,
                    "evaluation_annotation": False,
                    "evaluation_compute": False,
                },
            )
            source = image_files(settings).validate_root(str(_path(source_root)))
            require(
                not self.preferences.is_relative_to(source) and not source.is_relative_to(self.preferences),
                "ENTRY_PROFILE_OVERLAP",
                "图片目录与应用配置目录必须分开",
                422,
            )
            announce("CREATING", "正在建立图库记录；原图片保持在原位置…")
            initialize(settings)
            with offline(settings):
                c = build(settings)
                try:
                    with c.store.write() as tx:
                        library = c.assets.register(tx, str(source), source.name[:120] or "我的图库")
                finally:
                    c.store.engine.dispose()
            announce("CREATED", "图库已建立，接下来选择本次导入范围")
            return Entry(settings, new_library_id=library["library_id"], config_origin="NEW_DEFAULT")
        finally:
            self._action.release()
