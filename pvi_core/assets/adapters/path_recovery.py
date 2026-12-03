"""Read-only path mapping and atomic catalog updates; never moves source files."""

import ctypes
import hashlib
import os
import stat
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from sqlalchemy import text

from pvi_core.assets.adapters.files import path_key
from pvi_core.assets.adapters.scope_files import final_path, identity
from pvi_core.assets.adapters.windows_file_revision import open_journal
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import directory_guard, has_link

MAX_FILES = 4096
MAX_BYTES = 30 * 1024**3
MAX_SECONDS = 120


def stamp(value):
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)


def snapshot(repository, tx, library_id):
    library = repository.library(tx, library_id)
    require(not library["retired_at"], "LIBRARY_RETIRED", "合集登记已退役")
    rows = list(
        tx.connection.execute(
            text(
                "SELECT f.*,a.sha256 FROM asset_files f LEFT JOIN assets a USING(asset_id) "
                "WHERE library_id=:i ORDER BY file_id LIMIT :n"
            ),
            {"i": library_id, "n": MAX_FILES + 1},
        ).mappings()
    )
    require(
        len(rows) <= MAX_FILES, "PATH_RECOVERY_LIMIT", "最多核验4096条已登记路径；未截断范围", status=422
    )
    return {
        "store_id": repository.store.local_user(tx),
        "catalog": repository.store.revision(tx),
        "library": library,
        "files": [dict(row) for row in rows],
    }


def relocate(repository, tx, expected, verified):
    current = snapshot(repository, tx, expected["library"]["library_id"])
    require(
        checksum(current) == checksum(expected), "PATH_RECOVERY_STALE", "图库或文件登记已变化，请重新预检"
    )
    require(verified["can_apply"], "PATH_RECOVERY_INCOMPLETE", "只有全部已登记内容核验一致才可更新根目录")
    root = Path(verified["target_root"])
    for row in repository.libraries(tx):
        if row["library_id"] == expected["library"]["library_id"]:
            continue
        other = Path(row["root"])
        require(not (root.is_relative_to(other) or other.is_relative_to(root)), "LIBRARY_OVERLAP")
    for item in verified["items"]:
        tx.connection.execute(
            text(
                "UPDATE asset_files SET normalized_path=:p,size=:s,mtime_ns=:m,revision=revision+1,"
                "status=:status,status_before_disable=:before,error_code=NULL,last_seen_scan=NULL WHERE file_id=:i"
            ),
            {
                "p": path_key(root / item["relative_path"]),
                "s": item["size"],
                "m": item["mtime_ns"],
                "status": "AVAILABLE" if expected["library"]["enabled"] else "DISABLED",
                "before": None if expected["library"]["enabled"] else "AVAILABLE",
                "i": item["file_id"],
            },
        )
    tx.connection.execute(
        text("UPDATE libraries SET root=:r,root_key=:k,revision=revision+1 WHERE library_id=:i"),
        {"r": str(root), "k": path_key(root), "i": expected["library"]["library_id"]},
    )
    repository.store.bump(tx)
    result = {
        "library_id": expected["library"]["library_id"],
        "old_root": expected["library"]["root"],
        "root": str(root),
        "file_count": len(verified["items"]),
        "state": "VERIFIED",
        "library_revision": expected["library"]["revision"] + 1,
        "snapshot_checksum": checksum(expected),
        "mapping_checksum": verified["mapping_checksum"],
    }
    repository.store.audit(tx, "assets.root_relocation", result["library_id"], result)
    return result


@contextmanager
def readonly_handle(path):
    """Windows denies write/delete sharing until the catalog commit has completed."""
    if os.name != "nt":
        with path.open("rb") as stream:
            yield stream
        return
    import msvcrt
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = api.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), "无法独占写入权限核验文件", str(path))
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        api.CloseHandle(handle)
        raise
    with os.fdopen(fd, "rb") as stream:
        yield stream


@contextmanager
def verify_mapping(images, data, target_root, *, max_seconds=None, pin_files=True, evidence=None):
    root = images.validate_root(target_root)
    old_root = Path(data["library"]["root"])
    require(
        path_key(root) == path_key(old_root)
        or not (root.is_relative_to(old_root) or old_root.is_relative_to(root)),
        "LIBRARY_OVERLAP",
        "新旧根目录不得互相嵌套",
    )
    require(0 < len(data["files"]) <= MAX_FILES, "PATH_RECOVERY_EMPTY", "没有可按内容身份核验的已登记路径")
    max_seconds = MAX_SECONDS if max_seconds is None else max_seconds
    deadline = time.monotonic() + max_seconds
    total = hashed = reused = 0
    items, handles, proofs = [], [], {}
    counts = {"MATCHED": 0, "MISSING": 0, "CHANGED": 0, "UNVERIFIED": 0, "UNREADABLE": 0}
    with ExitStack() as stack:
        stack.enter_context(directory_guard(root))
        root_id = identity(root)
        journal = stack.enter_context(open_journal(root, evidence is not None))
        guarded = set()
        for row in data["files"]:
            require(
                time.monotonic() <= deadline,
                "PATH_RECOVERY_LIMIT",
                f"预检超过{max_seconds}秒，请缩小已登记范围或另行评估规模",
            )
            original = Path(row["normalized_path"])
            require(original.is_relative_to(old_root), "ROOT_POLICY_VIOLATION")
            relative = original.relative_to(old_root)
            path = root / relative
            item = {
                "file_id": row["file_id"],
                "asset_id": row["asset_id"],
                "relative_path": relative.as_posix(),
            }
            state = "UNVERIFIED"
            stream = None
            try:
                if row["sha256"] is None:
                    items.append(item | {"state": state, "reason_code": "NO_REGISTERED_CONTENT_IDENTITY"})
                    counts[state] += 1
                    continue
                if not path.exists():
                    state = "MISSING"
                    raise PVIError("ASSET_FILE_MISSING", "目标路径缺失")
                require(not has_link(path), "ROOT_POLICY_VIOLATION")
                if path.parent not in guarded:
                    stack.enter_context(directory_guard(path.parent))
                    guarded.add(path.parent)
                stream = stack.enter_context(readonly_handle(path))
                before = os.fstat(stream.fileno())
                require(stat.S_ISREG(before.st_mode), "UNSUPPORTED_FILE")
                require(path_key(final_path(stream)) == path_key(path), "ROOT_POLICY_VIOLATION")
                require(before.st_size <= images.source_limit("ingest"), "FILE_TOO_LARGE")
                total += before.st_size
                require(total <= MAX_BYTES, "PATH_RECOVERY_LIMIT", "累计核验字节超过30GiB；未进行部分更新")
                revision = journal.revision(stream) if journal else None
                prior = evidence.get(row["file_id"]) if evidence is not None else None
                proof = (str(path), stamp(before), revision, row["sha256"])
                if revision is not None and proof == prior:
                    digest = row["sha256"]
                    reused += 1
                else:
                    sha256 = hashlib.sha256()
                    while chunk := stream.read(1024**2):
                        require(
                            time.monotonic() <= deadline, "PATH_RECOVERY_LIMIT",
                            f"预检超过{max_seconds}秒；未进行部分更新",
                        )
                        sha256.update(chunk)
                        hashed += len(chunk)
                    digest = sha256.hexdigest()
                after, current = os.fstat(stream.fileno()), path.stat()
                require(stamp(before) == stamp(after) == stamp(current), "CHANGED_DURING_READ")
                state = "MATCHED" if digest == row["sha256"] else "CHANGED"
                if revision is not None:
                    require(journal.revision(stream) == revision, "CHANGED_DURING_READ")
                    if state == "MATCHED":
                        proofs[row["file_id"]] = proof
                item.update(
                    state=state,
                    size=after.st_size,
                    mtime_ns=after.st_mtime_ns,
                    device=after.st_dev,
                    inode=after.st_ino,
                    sha256=digest,
                )
                if state == "CHANGED":
                    item["reason_code"] = "CONTENT_IDENTITY_CHANGED"
                if pin_files:
                    handles.append((path, stream, stamp(after), revision))
            except (OSError, PVIError) as exc:
                if isinstance(exc, PVIError) and exc.code == "PATH_RECOVERY_LIMIT":
                    raise
                state = state if state == "MISSING" else "UNREADABLE"
                item.update(
                    state=state, reason_code=exc.code if isinstance(exc, PVIError) else "PATH_UNREADABLE"
                )
            finally:
                if not pin_files and stream is not None:
                    stream.close()
            counts[state] += 1
            items.append(item)
        require(identity(root) == root_id, "ROOT_POLICY_VIOLATION")
        result = {
            "target_root": str(root),
            "root_identity": root_id,
            "snapshot_checksum": checksum(data),
            "items": items,
            "counts": counts,
            "file_count": len(items),
            "read_bytes": total,
            "can_apply": counts["MATCHED"] == len(items),
        }
        result["mapping_checksum"] = checksum(result)
        if evidence is not None:
            result.update(hashed_bytes=hashed, reused_files=reused, proofs=proofs)
        # Keep all verified descriptors and pinned directories through the caller's commit.
        for path, stream, expected, revision in handles:
            require(stamp(os.fstat(stream.fileno())) == expected == stamp(path.stat()), "CHANGED_DURING_READ")
            if revision is not None:
                require(journal.revision(stream) == revision, "CHANGED_DURING_READ")
        if journal:
            journal.check()
        yield result
