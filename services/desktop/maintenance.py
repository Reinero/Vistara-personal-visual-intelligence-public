"""Offline desktop maintenance; no server endpoint and no original-file mutations."""

import hashlib
import json
import os
import re
import sqlite3
import shutil
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from pvi_core.bootstrap.container import maintenance as operations
from pvi_core.bootstrap.container import maintenance_store
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import directory_guard, has_link

_HEX = r"[a-f0-9]{64}"
_RENDITION = re.compile(rf"(?:{_HEX}\.json|{_HEX}-{_HEX}\.bin)$")
_MODEL = re.compile(rf"(?:{_HEX}\.input|access\.json)$")


def _thumbnail_entries(root):
    for path in root.iterdir():
        require(not has_link(path), "MAINTENANCE_UNSAFE_PATH")
        if path.is_file():
            yield path
            continue
        version = re.fullmatch(r"thumb-v1-([0-9]{2,4})", path.name)
        if path.is_dir() and version and 64 <= int(version[1]) <= 2048:
            with directory_guard(path):
                yield from path.iterdir()


def _digest(path, info):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        require(
            not has_link(path)
            and opened.st_nlink == 1
            and (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns),
            "CACHE_PREVIEW_STALE",
        )
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
        after = path.stat()
        require(
            not has_link(path)
            and after.st_nlink == 1
            and (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns),
            "CACHE_PREVIEW_STALE",
        )
    return digest.hexdigest()


def _path(value):
    path = Path(value).absolute()
    require(not has_link(path), "MAINTENANCE_UNSAFE_PATH", "维护路径不能使用链接或重解析点", 422)
    return path.resolve()


def _roots(database):
    if not database.is_file():
        return []
    require(not has_link(database), "MAINTENANCE_UNSAFE_PATH")
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            # Includes disabled libraries: disabling a root never authorizes maintenance writes there.
            return [Path(row[0]).absolute().resolve() for row in db.execute("SELECT root FROM libraries")]
    except sqlite3.DatabaseError as exc:
        raise PVIError("MAINTENANCE_DATABASE_UNREADABLE", "无法核验图库目录，维护操作已停止", 409) from exc


def _outside(path, forbidden):
    require(
        all(not path.is_relative_to(root) and not root.is_relative_to(path) for root in forbidden),
        "MAINTENANCE_TARGET_OVERLAP",
        "目标必须独立于当前数据目录、所有登记图库和备份目录",
        422,
    )


def _new_target(settings, value, extra=()):
    target, data = _path(value), _path(settings.data_dir)
    _outside(target, [data, *_roots(data / "db/pvi.sqlite3"), *extra])
    require(not target.exists(), "MAINTENANCE_TARGET_EXISTS", "请选择尚不存在的新目录；不会覆盖已有目录", 409)
    require(target.parent.is_dir(), "MAINTENANCE_PARENT_MISSING", "请先选择已存在的父目录", 422)
    return target


def _summary(source, manifest, revision):
    return {
        "source": str(source),
        "format_version": manifest["format_version"],
        "schema": revision,
        "file_count": len(manifest["files"]),
        "manifest_checksum": checksum(manifest),
        "verified": True,
        "originals_included": False,
        "model_weights_included": False,
    }


def status(settings):
    data = _path(settings.data_dir)
    return {
        "data_dir": str(data),
        "database_exists": (data / "db/pvi.sqlite3").is_file(),
        "maintenance_requires_stopped": True,
        "originals_included": False,
        "model_weights_included": False,
    }


def backup(settings, destination):
    from services.desktop.runtime_controller import offline

    with offline(settings):
        target = _new_target(settings, destination)
        store = maintenance_store(settings)
        try:
            with directory_guard(target.parent):
                # offline() owns both app.lock and worker.lock for this entire call.
                # locked is deliberately not an exposed controller/UI option.
                operations().backup(store, settings.data_dir, target, locked=True)
                manifest, revision = operations().inspect_backup(target)
                return _summary(target, manifest, revision) | {"backup": str(target)}
        finally:
            store.engine.dispose()


def verify(settings, source):
    from services.desktop.runtime_controller import offline

    with offline(settings):
        source = _path(source)
        with directory_guard(source):
            manifest, revision = operations().inspect_backup(source)
            return _summary(source, manifest, revision)


def migrate(settings, backup_destination=None, *, preflight=None, progress=None):
    from services.desktop.runtime_controller import offline

    with offline(settings):
        if preflight is not None:
            preflight()
        store = maintenance_store(settings)
        try:
            previous = store.schema_version()
            try:
                store.check_schema()
            except PVIError as exc:
                if exc.code != "SCHEMA_MISMATCH":
                    raise
            else:
                return {"migrated": False, "schema": previous, "backup": None, "already_current": True}
            require(backup_destination, "MIGRATION_BACKUP_REQUIRED", "升级前必须选择一个新备份目录", 422)
            target = _new_target(settings, backup_destination)
            with directory_guard(target.parent):
                # Both runtime locks remain owned by offline() until migration completes.
                operations().backup_for_upgrade(store, settings.data_dir, target, locked=True, progress=progress)
            if progress:
                progress("UPGRADING", "备份校验已通过，正在升级数据库…")
            try:
                store.initialize()
                store.check_schema()
            except Exception as exc:
                raise PVIError(
                    "DATABASE_MIGRATION_FAILED",
                    f"数据库升级失败；备份保留于 {target}。未宣称原库已回滚，可将备份恢复到新目录。",
                    409,
                ) from exc
            return {
                "migrated": True,
                "schema": store.schema_version(),
                "previous_schema": previous,
                "backup": str(target),
                "already_current": False,
            }
        finally:
            store.engine.dispose()


def restore(settings, source, target, expected_backup_checksum):
    from services.desktop.runtime_controller import offline

    with offline(settings):
        source = _path(source)
        with directory_guard(source):
            manifest, revision = operations().inspect_backup(source)
            require(
                checksum(manifest) == expected_backup_checksum,
                "BACKUP_CHANGED",
                "备份已变化，请重新校验",
                409,
            )
            target = _new_target(settings, target, [source, *_roots(source / "pvi.sqlite3")])
            with directory_guard(target.parent):
                result = operations().restore(source, target)
            return (
                _summary(source, manifest, revision)
                | result
                | {
                    "current_data_unchanged": True,
                    "activated": False,
                }
            )


def _inventory(settings):
    data = _path(settings.data_dir)
    store = maintenance_store(settings)
    try:
        with store.read() as tx:
            from sqlalchemy import text

            refs = set(
                tx.connection.execute(
                    text("SELECT thumbnail_ref FROM assets WHERE thumbnail_ref IS NOT NULL")
                ).scalars()
            )
    finally:
        store.engine.dispose()
    candidates, unknown = [], 0
    for kind, folder, pattern in (
        ("orphan_thumbnail", "thumbnails", None),
        ("display_preview", "renditions-cache", _RENDITION),
        ("model_input", "model-input-cache", _MODEL),
    ):
        root = data / folder
        if not root.exists():
            continue
        require(not has_link(root), "MAINTENANCE_UNSAFE_PATH")
        with directory_guard(root):
            entries = _thumbnail_entries(root) if pattern is None else root.iterdir()
            for path in entries:
                require(not has_link(path), "MAINTENANCE_UNSAFE_PATH", "缓存中有链接，已停止清理", 409)
                if not path.is_file():
                    continue
                info = path.stat()
                require(info.st_nlink == 1, "MAINTENANCE_UNSAFE_PATH", "缓存文件有硬链接，已停止清理", 409)
                relative = path.relative_to(root).as_posix()
                owned = (
                    bool(re.fullmatch(rf"{_HEX}\.(?:png|webp)", path.name)) and relative not in refs
                    if pattern is None
                    else bool(pattern.fullmatch(path.name))
                )
                if not owned:
                    # Lock files and referenced thumbnails are intentionally retained too.
                    unknown += 1
                    continue
                candidates.append(
                    {
                        "kind": kind,
                        "relative_path": path.relative_to(data).as_posix(),
                        "size": info.st_size,
                        "mtime_ns": info.st_mtime_ns,
                        "device": info.st_dev,
                        "inode": info.st_ino,
                        "sha256": _digest(path, info),
                    }
                )
    candidates.sort(key=lambda row: row["relative_path"])
    body = {"version": 1, "data_dir": str(data), "files": candidates}
    return body | {
        "preview_checksum": checksum(body),
        "file_count": len(candidates),
        "byte_count": sum(row["size"] for row in candidates),
        "retained_count": unknown,
    }


def preview_cache(settings):
    from services.desktop.runtime_controller import offline

    with offline(settings):
        return _inventory(settings)


def clean_cache(settings, expected_preview):
    from services.desktop.runtime_controller import offline

    with offline(settings):
        current = _inventory(settings)
        require(
            current["preview_checksum"] == expected_preview,
            "CACHE_PREVIEW_STALE",
            "缓存清单已变化，请重新预检后清理",
            409,
        )
        data = _path(settings.data_dir)
        deleted, reclaimed = 0, 0
        try:
            for row in current["files"]:
                path = data / row["relative_path"]
                require(path.is_relative_to(data), "MAINTENANCE_UNSAFE_PATH")
                with directory_guard(path.parent):
                    require(not has_link(path) and path.stat().st_nlink == 1, "MAINTENANCE_UNSAFE_PATH")
                    info = path.stat()
                    require(
                        (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                        == (row["device"], row["inode"], row["size"], row["mtime_ns"]),
                        "CACHE_PREVIEW_STALE",
                    )
                    require(_digest(path, info) == row["sha256"], "CACHE_PREVIEW_STALE")
                    path.unlink()  # Only individually checked disposable files; never recurse-delete directories.
                    deleted += 1
                    reclaimed += row["size"]
        except (OSError, PVIError) as exc:
            raise PVIError(
                "CACHE_CLEAN_INCOMPLETE",
                f"已清理{deleted}项缓存，剩余项保留；请重新预检。没有回滚已删除的可重建缓存。",
                409,
            ) from exc
        return {"deleted": deleted, "reclaimed_bytes": reclaimed, "retained_count": current["retained_count"]}


_RELOCATION_ROOT_EXCLUSIONS = {"runtime", "app.lock"}


def data_footprint(root):
    """Logical bytes at inspection time; never open file contents or follow links."""
    total = transfer = skipped = 0
    stack = [(root, True)]
    while stack:
        folder, copied = stack.pop()
        try:
            with directory_guard(folder), os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        skipped += 1
                        continue
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        skipped += 1
                        continue
                    included = copied and (folder != root or entry.name not in _RELOCATION_ROOT_EXCLUSIONS)
                    if stat.S_ISDIR(info.st_mode):
                        stack.append((Path(entry.path), included))
                    elif stat.S_ISREG(info.st_mode):
                        total += info.st_size
                        if included:
                            transfer += info.st_size
                            if info.st_nlink > 1:
                                skipped += 1
                    else:
                        skipped += 1
        except (OSError, PVIError):
            skipped += 1
    return {"total_bytes": total, "migration_bytes": transfer, "unverified_entries": skipped}


def data_location_target(settings, destination):
    require(Path(destination).is_absolute(), "MAINTENANCE_TARGET_INVALID", "请输入新数据目录的绝对路径。", 422)
    target = _new_target(settings, destination)
    try:
        type(settings).model_validate(settings.model_dump() | {"data_dir": target})
    except ValueError as exc:
        raise PVIError("MAINTENANCE_TARGET_INVALID", "目标不能位于程序源码目录中。", 422) from exc
    return target


def relocate_data(settings, profile, destination):
    # Caller holds the app lock. Acquire the remaining runtime locks before copying.
    from filelock import FileLock
    from pvi_core.assets.adapters.scope_files import change_time_ns
    from services.desktop.runtime_controller import write_profile

    source = settings.data_dir
    runtime = source / "runtime"
    with (directory_guard(source), FileLock(str(runtime / "worker.lock"), timeout=0),
          FileLock(str(runtime / "model-gpu.lock"), timeout=0)):
        target = data_location_target(settings, destination)
        with directory_guard(target.parent):
            estimate = data_footprint(source)
            require(shutil.disk_usage(target.parent).free >= estimate["migration_bytes"],
                    "MAINTENANCE_SPACE_LOW", "目标磁盘的可用空间不足以复制图库数据。", 409)
            temporary = Path(tempfile.mkdtemp(prefix=".pvi-relocation-", dir=target.parent))
            try:
                def copy(entry, clone, *, top=False):
                    require(not has_link(entry), "MAINTENANCE_UNSAFE_PATH", "数据目录内存在链接，迁移已停止。")
                    if entry.is_dir():
                        clone.mkdir(exist_ok=True)
                        with directory_guard(entry):
                            for child in entry.iterdir():
                                if top and child.name in _RELOCATION_ROOT_EXCLUSIONS:
                                    continue
                                copy(child, clone / child.name)
                    else:
                        before = entry.stat()
                        require(entry.is_file() and before.st_nlink == 1, "MAINTENANCE_UNSAFE_PATH")
                        hasher = hashlib.sha256()
                        with entry.open("rb") as raw, clone.open("xb") as output:
                            opened = os.fstat(raw.fileno())
                            require((opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) ==
                                    (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns),
                                    "MAINTENANCE_COPY_MISMATCH", "复制期间源文件身份变化。")
                            while chunk := raw.read(1024 * 1024):
                                output.write(chunk)
                                hasher.update(chunk)
                        after = entry.stat()
                        require((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) ==
                                (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns),
                                "MAINTENANCE_COPY_MISMATCH", "复制期间源文件变化。")
                        shutil.copystat(entry, clone)
                        digest = hasher.hexdigest()
                        require(_digest(clone, clone.stat()) == digest,
                                "MAINTENANCE_COPY_MISMATCH", "复制校验失败，原图库配置已保留。")
                copy(source, temporary, top=True)
                # Copied staging files have new identities. Rebind only verified
                # receipts whose original staged identity still matches exactly.
                for marker in (temporary / "staging").glob("people-job-*/*.source"):
                    old = source / marker.relative_to(temporary)
                    old_file, new_file = old.with_suffix(""), marker.with_suffix("")
                    if not old_file.is_file() or not new_file.is_file():
                        continue
                    try:
                        stamp = json.loads(marker.read_bytes())
                    except (OSError, ValueError):
                        continue
                    if not isinstance(stamp, list):
                        continue
                    info = old_file.stat()
                    if len(stamp) == 5 and stamp[1:] == [
                            info.st_ino, info.st_size, info.st_mtime_ns, change_time_ns(old_file, info)]:
                        info = new_file.stat()
                        marker.write_text(json.dumps([stamp[0], info.st_ino, info.st_size, info.st_mtime_ns,
                                                      change_time_ns(new_file, info)]))
                with closing(sqlite3.connect((temporary / "db/pvi.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                    require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)],
                            "MAINTENANCE_DATABASE_UNREADABLE", "迁移副本的 SQLite 校验失败。")
                require(not target.exists(), "MAINTENANCE_TARGET_EXISTS", "目标已存在，迁移已停止。", 409)
                os.rename(temporary, target)
                try:
                    write_profile(settings.model_copy(update={"data_dir": target}), profile)
                except Exception as exc:
                    raise PVIError("CONFIG_SAVE_FAILED", f"已复制到 {target}，但未切换运行配置。", 409) from exc
            finally:
                if (temporary.exists() and temporary.parent == target.parent
                        and temporary.name.startswith(".pvi-relocation-") and not has_link(temporary)):
                    shutil.rmtree(temporary)
        return target


def restart_after_relocation(profile, original, relocated, error=None):
    from pvi_core.platform.config import load_settings
    from services.desktop.runtime_controller import RuntimeController, offline, write_profile

    restart = RuntimeController()
    if relocated:
        try:
            return restart.start(profile)
        except (PVIError, OSError):
            target = load_settings(profile)
            if restart.core_session(target):
                restart.stop(target)
            # If startup is still in progress, wait for or stop just the child
            # we launched before reopening the previous copy.
            if restart.child is not None and restart.child.poll() is None:
                restart.child.terminate()
                restart.child.wait(timeout=15)
            with offline(target), offline(original):
                write_profile(original, profile)
            error = "新目录启动失败，已切回原图库。迁移副本已保留。"
    if error:
        try:
            (original.data_dir / "runtime/data-relocation.json").write_text(
                json.dumps({"state": "FAILED", "message": error}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass  # Failure to write a notice must not block reopening.
    return RuntimeController().start(profile)
