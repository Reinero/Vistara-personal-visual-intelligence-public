"""Durable coordination for same-volume Windows file changes."""
import ctypes
import hashlib
import json
import logging
import os
import stat
import tempfile
import threading
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from filelock import FileLock, Timeout
from sqlalchemy import text

from pvi_core.assets.adapters.file_mutations import (
    checked_delete,
    checked_file,
    checked_rename,
    identity,
    rename_handle,
    require_single_stream,
)
from pvi_core.assets.adapters.scope_files import final_path
from pvi_core.kernel.people_move_reservation import KEY, ROOTS_KEY, move_record, pending_move
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import directory_guard, has_link, path_key

logger = logging.getLogger(__name__)


def validate_catalogue(c, tx, intent, *, conflict_code="MOVE_PREVIEW_STALE"):
    for library_id, root in intent["roots"].items():
        row = c.assets.library(tx, library_id)
        require(row["enabled"] and row["root"] == root, conflict_code, "合集登记已变化。")
        require(not c.jobs.busy(tx, library_id), "LIBRARY_BUSY", "请等待相关合集的入库任务完成后再移动。")
    actual = tx.connection.execute(text("""
        SELECT count(*) FROM json_each(:rows) i
        JOIN asset_files f ON f.file_id=json_extract(i.value,'$.file_id')
        JOIN assets a ON a.asset_id=f.asset_id
        JOIN asset_visibility v ON v.asset_id=a.asset_id
        WHERE f.status='AVAILABLE' AND v.hidden=0 AND a.retired_at IS NULL
          AND f.library_id=json_extract(i.value,'$.library_id')
          AND f.normalized_path=json_extract(i.value,'$.source')
          AND f.revision=json_extract(i.value,'$.revision')
          AND f.asset_id=json_extract(i.value,'$.asset_id') AND a.sha256=json_extract(i.value,'$.sha256')
          AND NOT EXISTS(
              SELECT 1 FROM asset_files t WHERE t.library_id=:destination
              AND t.normalized_path=json_extract(i.value,'$.target_key') AND t.file_id!=f.file_id
          )
        """), {"rows": json.dumps(intent["rows"]), "destination": intent["library_id"]}).scalar_one()
    require(actual == len(intent["rows"]), conflict_code, "文件或目标登记已变化，请重新预览。")


@contextmanager
def operation_lock(c):
    runtime = c.settings.data_dir / "runtime"
    runtime.mkdir(exist_ok=True)
    lock = FileLock(str(runtime / "people-move.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout as exc:
        raise PVIError("PEOPLE_MOVE_BUSY", "原图正在改名、移动或恢复，请稍后重试。", 409) from exc
    try:
        yield
    finally:
        lock.release()


def clear_intent(tx):
    tx.connection.execute(text("DELETE FROM app_state WHERE name IN (:key,:roots)"), {"key": KEY, "roots": ROOTS_KEY})


def matches(path, expected):
    try:
        return not has_link(path) and path.is_file() and identity(path) == expected
    except FileNotFoundError:
        return False


def rename_verified(api, handle, target, expected):
    rename_handle(api, handle, target)
    require(matches(target, expected), "FILE_CHANGED", "移动后文件身份无法确认。")


def remove_empty_directory(api, handle):
    from ctypes import wintypes

    disposition = wintypes.BOOLEAN(True)
    change = api.SetFileInformationByHandle
    change.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    if not change(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
        error = ctypes.get_last_error()
        if error != 145:  # ERROR_DIR_NOT_EMPTY, including a concurrent file creation.
            raise ctypes.WinError(error)


def owns_directory(path, expected):
    try:
        return not has_link(path) and path.is_dir() and identity(path) == expected
    except FileNotFoundError:
        return False


def cleanup_destination(intent):
    creation = intent.get("created_destination")
    if not creation:
        return
    folder = Path(intent["folder"])
    name = creation["staging"]
    require(name.startswith(".pvi-move-") and Path(name).name == name,
            "MOVE_RECOVERY_REQUIRED", "移动清单中的临时目录无效。")
    staging = folder.parent / name
    for path in (folder, staging):
        if not owns_directory(path, creation["identity"]):
            continue
        try:
            with directory_guard(path, delete_access=True) as (api, handle):
                if owns_directory(path, creation["identity"]):
                    remove_empty_directory(api, handle)
        except (OSError, PVIError) as exc:
            if owns_directory(path, creation["identity"]):
                raise PVIError("MOVE_RECOVERY_REQUIRED", "原图已返回。目标目录暂无法清理，请关闭占用后重试。", 409) from exc


def rollback(c, intent):
    if intent.get("phase") == "reserved":
        # No rename is issued until the moving phase has committed.
        with c.store.write() as tx:
            clear_intent(tx)
        return
    errors = []
    for row in reversed(intent["rows"]):
        old, new = Path(row["source"]), Path(row["target"])
        if old == new:
            continue
        try:
            if matches(old, row["identity"]):
                continue
            if "phase" not in intent and old.is_file() and not has_link(new) and not new.exists():
                # Older journals did not distinguish preparation. Accept an in-place external
                # replacement only when its protected bytes still match and the target is absent.
                with directory_guard(old.parent), checked_file(old, identity(old), row["sha256"]):
                    require(not has_link(new) and not new.exists(), "MOVE_RECOVERY_REQUIRED")
                continue
            require(not old.exists() and matches(new, row["identity"]), "MOVE_RECOVERY_REQUIRED")
            with directory_guard(old.parent), directory_guard(new.parent):
                with checked_file(new, row["identity"], row["sha256"]) as (api, handle):
                    rename_verified(api, handle, old, row["identity"])
        except (OSError, PVIError):
            errors.append(old.name)
    if errors:
        raise PVIError("MOVE_RECOVERY_REQUIRED", "上次原图改名或移动需要恢复。请检查原目录、目标目录和同名文件，再重试。",
                       409, files=errors[:10])
    cleanup_destination(intent)
    with c.store.write() as tx:
        clear_intent(tx)


def recover(c):
    with operation_lock(c):
        recover_pending(c)


def recover_at_startup(c):
    try:
        recover(c)
    except (OSError, PVIError) as exc:
        logger.warning("Interrupted file move retained for recovery (%s)", getattr(exc, "code", type(exc).__name__))


def guard_destination(folder, intent, guards):
    state = intent.get("destination_state")
    if state is not None:
        previously_present = state["exists"]
        anchor = folder if previously_present else folder.parent
        try:
            guards.enter_context(directory_guard(anchor))
            unchanged = folder.is_dir() if previously_present else not folder.exists()
            require(unchanged and not has_link(folder) and identity(anchor) == state["identity"], "MOVE_PREVIEW_STALE")
        except (OSError, PVIError) as exc:
            raise PVIError("MOVE_PREVIEW_STALE", "目标目录已变化或不可用，请重新预览。", 409) from exc
        return not previously_present

    if not folder.is_dir():
        require(intent["create"], "MOVE_FOLDER_NOT_FOUND", "目标目录已移走。")
        guards.enter_context(directory_guard(folder.parent))
        return True
    guards.enter_context(directory_guard(folder))
    return False


def move_files(c, intent, guards):
    folder = Path(intent["folder"])
    create_folder = guard_destination(folder, intent, guards)
    parents = {folder}
    moves = []
    for row in intent["rows"]:
        old, new = Path(row["source"]), Path(row["target"])
        if old.parent not in parents:
            guards.enter_context(directory_guard(old.parent))
            parents.add(old.parent)
        if "destination_state" in intent:
            require(matches(old, row["identity"]), "FILE_CHANGED")
            require(old == new or not new.exists(), "MOVE_PREVIEW_STALE", "目标已有同名文件，请重新预览。")
            actual = old
        else:
            actual = old if old.exists() else new
        api, handle = guards.enter_context(checked_file(actual, row["identity"], row["sha256"]))
        if actual != new:
            moves.append((api, handle, new, row["identity"]))
    if create_folder:
        # Publish the destination only after its identity has been journaled.
        staging = Path(tempfile.mkdtemp(prefix=".pvi-move-", dir=folder.parent))
        expected = identity(staging)
        api, handle = guards.enter_context(directory_guard(staging, delete_access=True))
        require(owns_directory(staging, expected), "MOVE_PREVIEW_STALE", "临时目录已变化，请重新预览。")
        creation = {"staging": staging.name, "identity": expected}
        try:
            mark_moving(c, intent, created_destination=creation)
        except Exception:
            remove_empty_directory(api, handle)
            raise
        require(not folder.exists() and not has_link(folder), "MOVE_PREVIEW_STALE", "目标目录已变化，请重新预览。")
        rename_handle(api, handle, folder)
        require(owns_directory(folder, creation["identity"]), "MOVE_PREVIEW_STALE", "目标目录已变化，请重新预览。")
    elif moves:
        mark_moving(c, intent)
    for move in moves:
        rename_verified(*move)


def mark_moving(c, intent, **fields):
    with c.store.write() as tx:
        updated = tx.connection.execute(text("""
            UPDATE app_state SET value=:value WHERE name=:name AND value=:reserved
            """), {"name": KEY, "value": move_record(intent | {"phase": "moving"} | fields),
                   "reserved": move_record(intent | {"phase": "reserved"})})
        require(updated.rowcount == 1, "MOVE_RECOVERY_REQUIRED", "移动清单已经变化，请检查后重试。")


def register_recovery(c):
    if os.name != "nt":
        return
    try:
        with c.store.read() as tx:
            waiting = pending_move(tx) is not None
    except PVIError as exc:
        logger.warning("Local file journal requires review (%s)", exc.code)
    else:
        if waiting:
            threading.Thread(target=recover_at_startup, args=(c,), daemon=True, name="local-file-recovery").start()


def recover_pending(c):
    """Recover a previous operation while the caller holds operation_lock."""
    with c.store.read() as tx:
        intent = pending_move(tx)
    if intent and intent.get("transfer"):
        try:
            recover_transfer(c, intent)
        except (OSError, PVIError) as exc:
            raise PVIError("MOVE_RECOVERY_REQUIRED", "传输恢复未完成，已保留日志。请检查源文件、目标文件和占用后重试。", 409) from exc
    elif intent:
        rollback(c, intent)


def reserve(c, tx, intent, *, conflict_code="MOVE_PREVIEW_STALE"):
    validate_catalogue(c, tx, intent, conflict_code=conflict_code)
    tx.connection.execute(text("INSERT INTO app_state(name,value) VALUES(:name,:value)"), [
        {"name": KEY, "value": move_record(intent | {"phase": "reserved"})},
        {"name": ROOTS_KEY, "value": json.dumps(sorted(intent["roots"]))},
    ])


def execute(c, args, intent, commit):
    """Move verified handles first, then commit catalogue and receipt atomically."""
    def write(tx):
        result = commit(tx)
        clear_intent(tx)
        return result

    try:
        with ExitStack() as guards:
            move_files(c, intent, guards)
            return c.store.mutate(*args, write)
    except Exception as exc:
        with c.store.read() as tx:
            waiting = pending_move(tx)
        if waiting:
            rollback(c, waiting)
        elif replayed := c.store.replay(*args):
            return replayed
        if isinstance(exc, OSError):
            raise PVIError("MOVE_IO_FAILED", "无法读取文件或创建目录，请检查磁盘与权限。", 409) from exc
        raise


def save_transfer(tx, intent, phase):
    tx.connection.execute(text("UPDATE app_state SET value=:v WHERE name=:key"),
                          {"v": move_record(intent | {"phase": phase}), "key": KEY})


def set_copy_mtime(stream, nanoseconds):
    """Set the NTFS modification time on our open staging handle."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    ticks = nanoseconds // 100 + 116444736000000000
    timestamp = wintypes.FILETIME(ticks & 0xffffffff, ticks >> 32)
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                ctypes.POINTER(wintypes.FILETIME)]
    if not api.SetFileTime(msvcrt.get_osfhandle(stream.fileno()), None, None, ctypes.byref(timestamp)):
        raise ctypes.WinError(ctypes.get_last_error())


def staged_transfer(c, args, intent, source, target, cut, row, commit):
    limit = c.settings.image_stages.ingest_source_bytes
    with source.open("rb") as stream:
        info = os.fstat(stream.fileno())
        source_id = f"{info.st_dev}:{info.st_ino}"
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit
                and path_key(final_path(stream)) == path_key(source)
                and identity(source) == source_id and (not row or source_id == row["identity"]), "FILE_CHANGED")
        import msvcrt

        require_single_stream(msvcrt.get_osfhandle(stream.fileno()))
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".pvi-paste-", suffix=".tmp",
                                         delete=False) as output:
            temp = Path(output.name)
            intent.update(transfer=True, cut=cut, source=str(source), target=str(target),
                          source_id=source_id, source_size=info.st_size, source_mtime=info.st_mtime_ns,
                          temp=str(temp), copy_id=identity(temp))
            try:
                with c.store.write() as tx:
                    reserve(c, tx, intent)
            except Exception:
                output.close()
                if matches(temp, intent["copy_id"]):
                    checked_delete(temp, intent["copy_id"], hashlib.sha256(b"").hexdigest())
                raise
            digest = hashlib.sha256()
            remaining = info.st_size
            while part := stream.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(part)
                require(remaining >= 0, "FILE_CHANGED")
                digest.update(part)
                output.write(part)
            output.flush()
            os.fsync(output.fileno())
            set_copy_mtime(output, info.st_mtime_ns)
        sha = digest.hexdigest()
        require(remaining == 0 and os.fstat(stream.fileno()).st_mtime_ns == info.st_mtime_ns
                and matches(source, source_id) and (not row or sha == row["sha256"]), "FILE_CHANGED")
    intent["sha256"] = sha
    with c.store.write() as tx:
        save_transfer(tx, intent, "publishing")
    checked_rename(temp, target, intent["copy_id"], sha)

    def commit_copy(tx):
        if not cut:
            # Allow the shared attachment operation inside this same writer transaction.
            clear_intent(tx)
        response = commit(tx)
        if cut:
            save_transfer(tx, intent, "committed")
        return response

    with checked_file(target, intent["copy_id"], sha):
        with checked_file(source, source_id, sha) if cut else nullcontext():
            response = c.store.mutate(*args, commit_copy)[1]
    if cut:
        recover_transfer(c, intent | {"phase": "committed"})
    return response


def recover_transfer(c, intent):
    """Before commit preserve the source; after commit preserve the verified destination."""
    target, source, temp = (Path(intent[key]) for key in ("target", "source", "temp"))
    sha = intent.get("sha256")
    require(temp.parent == target.parent and temp.name.startswith(".pvi-paste-")
            and temp.name.endswith(".tmp"), "MOVE_RECOVERY_REQUIRED")
    with directory_guard(target.parent), directory_guard(source.parent):
        require(identity(target.parent) == intent["destination_state"]["identity"], "MOVE_RECOVERY_REQUIRED")
        if intent["phase"] == "committed":
            with checked_file(target, intent["copy_id"], sha):
                if os.path.lexists(source):
                    checked_delete(source, intent["source_id"], sha, single_stream=True)
        else:
            # Never discard the last recoverable bytes when the original vanished or changed.
            require(matches(source, intent["source_id"]), "MOVE_RECOVERY_REQUIRED")
            info = source.stat()
            require((info.st_size, info.st_mtime_ns) == (intent["source_size"], intent["source_mtime"]),
                    "MOVE_RECOVERY_REQUIRED")
            guard = checked_file(source, intent["source_id"], sha, delete_access=False) if sha else nullcontext()
            with guard:
                if matches(target, intent["copy_id"]):
                    checked_delete(target, intent["copy_id"], sha)
                if matches(temp, intent["copy_id"]):
                    with temp.open("rb") as staged:
                        partial_sha = hashlib.file_digest(staged, "sha256").hexdigest()
                    checked_delete(temp, intent["copy_id"], partial_sha)
    with c.store.write() as tx:
        clear_intent(tx)
