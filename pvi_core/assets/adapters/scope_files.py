"""Bounded, read-only scope enumeration and content hashing."""

import ctypes
import hashlib
import os
import stat
import tempfile
import time
from pathlib import Path

from pvi_core.assets.adapters.files import has_link, path_key
from pvi_core.assets.raster import INLINE_SOURCE_BYTES, DiskRaster
from pvi_core.assets.scope_types import item_id
from pvi_core.kernel.tag_types import canonical, require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import directory_guard


def identity(path):
    value = path.stat()
    return {"device": value.st_dev, "inode": value.st_ino}


def final_path(stream):
    if os.name != "nt":
        return Path(os.readlink(f"/proc/self/fd/{stream.fileno()}"))
    import msvcrt
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    api.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    size = api.GetFinalPathNameByHandleW(msvcrt.get_osfhandle(stream.fileno()), buffer, len(buffer), 0)
    require(0 < size < len(buffer), "ROOT_POLICY_VIOLATION")
    return Path(buffer.value.removeprefix("\\\\?\\"))


def change_time_ns(path, info):
    if os.name != "nt":
        return info.st_ctime_ns
    # Windows stat on Python 3.11 reports creation time in st_ctime.
    # FileBasicInfo exposes the NTFS change time even if mtime was restored.
    from ctypes import wintypes
    api = ctypes.windll.kernel32
    create = api.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80, 7, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        return None
    try:
        basic = (ctypes.c_longlong * 5)()
        if api.GetFileInformationByHandleEx(wintypes.HANDLE(handle), 0, ctypes.byref(basic), ctypes.sizeof(basic)):
            return (basic[3] - 116444736000000000) * 100 if basic[3] else None
        return None
    finally:
        api.CloseHandle(wintypes.HANDLE(handle))


class ScopeFiles:
    def __init__(self, images):
        self.images = images

    def root(self, library):
        path = self.images.validate_root(library["root"])
        return path, identity(path)

    def read_manifest(self, data_dir, ref, maximum):
        path = data_dir / ref
        with directory_guard(path.parent):
            require(
                path.resolve().is_relative_to(data_dir.resolve()) and not has_link(path), "MANIFEST_CORRUPT"
            )
            with path.open("rb") as stream:
                require(path_key(final_path(stream)) == path_key(path), "MANIFEST_CORRUPT")
                require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "MANIFEST_CORRUPT")
                raw = stream.read(maximum + 1)
            require(len(raw) <= maximum, "MANIFEST_CORRUPT")
            return raw

    def write_manifest(self, data_dir, ref, token, raw):
        folder = data_dir / "ingest-manifests"
        folder.mkdir(exist_ok=True)
        with directory_guard(folder):
            require(folder.resolve().is_relative_to(data_dir.resolve()), "ROOT_POLICY_VIOLATION")
            # Exclusive creation prevents pre-existing links/hardlinks from redirecting a write.
            temp = folder / f"{token}.tmp"
            with temp.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            temp.replace(data_dir / ref)

    def entries(self, root, relative):
        path = root / relative
        with directory_guard(path):
            require(path.resolve().is_relative_to(root), "ROOT_POLICY_VIOLATION")
            # Caller bounds iteration; never list() an unbounded directory.
            with os.scandir(path) as entries:
                for entry in entries:
                    yield Path(entry.path)

    def inspect_metadata(self, path, root):
        require(not has_link(path) and path.resolve().is_relative_to(root), "ROOT_POLICY_VIOLATION")
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode), "UNSUPPORTED_FILE")
        return info

    def hash_file(self, path, root, expected_root, maximum, check, capture=False):
        with directory_guard(path.parent):
            require(identity(root) == expected_root, "ROOT_POLICY_VIOLATION")
            require(not has_link(path), "ROOT_POLICY_VIOLATION")
            with path.open("rb") as stream:
                opened = final_path(stream)
                require(
                    opened.is_relative_to(root) and path_key(opened) == path_key(path),
                    "ROOT_POLICY_VIOLATION",
                )
                before = os.fstat(stream.fileno())
                require(stat.S_ISREG(before.st_mode), "UNSUPPORTED_FILE")
                require(before.st_size <= maximum, "FILE_TOO_LARGE")
                digest, size = hashlib.sha256(), 0
                chunks = [] if capture is True else None
                while True:
                    check(0)
                    chunk = stream.read(min(1024 * 1024, maximum + 1 - size))
                    if not chunk:
                        break
                    size += len(chunk)
                    check(len(chunk))
                    require(size <= maximum, "FILE_TOO_LARGE")
                    digest.update(chunk)
                    if chunks is not None:
                        chunks.append(chunk)
                    elif capture:
                        capture.write(chunk)
                after = os.fstat(stream.fileno())
            current = path.stat()

            def stamp(s):
                return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)

            require(
                stamp(before) == stamp(after) == stamp(current) and size == before.st_size,
                "CHANGED_DURING_READ",
            )
            relative = os.path.normcase(path.relative_to(root).as_posix()).replace("\\", "/")
            item = {
                "manifest_item_id": item_id(relative),
                "relative_path": path.relative_to(root).as_posix(),
                "path_key": relative,
                "file_identity": {"device": after.st_dev, "inode": after.st_ino},
                "size": size,
                "mtime_ns": after.st_mtime_ns,
                "sha256": digest.hexdigest(),
                "state": "HASHED_PENDING_DECODE",
            }
            return (item, b"".join(chunks) if chunks is not None else None, after) if capture else item

    def inspect_item(self, library, row, entry, check, existing_thumbnail=None):
        root, root_id = self.root(library)
        require(root_id == row["root_identity"], "ROOT_POLICY_VIOLATION")
        if entry["size"] > INLINE_SOURCE_BYTES:
            with tempfile.TemporaryDirectory(prefix="pvi-scope-source-", dir=self.images.data_dir) as folder:
                with (Path(folder) / "snapshot").open("xb") as output:
                    return self.inspect_snapshot(row, entry, check, root, root_id, output, existing_thumbnail)
        return self.inspect_snapshot(row, entry, check, root, root_id, True, existing_thumbnail)

    def inspect_snapshot(self, row, entry, check, root, root_id, capture, existing_thumbnail=None):
        item, raw, stat_info = self.hash_file(
            root / entry["relative_path"], root, root_id, row["limits"]["max_bytes"], check, capture=capture
        )
        if capture is not True:
            capture.close()
            raw = DiskRaster(Path(capture.name), stat_info.st_size, item["sha256"])
        require(
            all(item[key] == entry[key] for key in ("sha256", "size", "mtime_ns", "file_identity")),
            "FILE_CHANGED_SINCE_PREVIEW",
        )
        try:
            return self.images.inspect_verified(raw, stat_info, row.get("decode_limits"), digest=item["sha256"],
                                                existing_thumbnail=existing_thumbnail, check=check)
        except PVIError as exc:
            if exc.code in {"ROOT_POLICY_VIOLATION", "PATH_UNREADABLE"}:
                raise PVIError(
                    "CACHE_STORAGE_INVALID", "Thumbnail cache path is unsafe or unavailable", 409
                ) from exc
            raise

    def prepare(self, library, selection, limits, expected_root, progress, known=None, record=None):
        root, root_id = self.root(library)
        require(root_id == expected_root, "ROOT_POLICY_VIOLATION")
        started = time.monotonic()
        counts = {
            "enumerated": 0,
            "directories": 0,
            "candidates": 0,
            "hashed": 0,
            "read_bytes": 0,
            "excluded": 0,
            "errors": 0,
            "skipped_by_reason": {},
        }
        known = known or {}
        change_times = {}
        counts.update(reused=0, originals_read=0)
        seen, directories, rows = set(), set(), []
        manifest_bytes = 0

        def check(size=0):
            counts["read_bytes"] += size
            require(counts["read_bytes"] <= limits["max_total_bytes"], "SCOPE_LIMIT_EXCEEDED",
                    f"本次读取超过 {limits['max_total_bytes']} 字节，重新准备可复用已核验文件。")
            require(time.monotonic() - started < limits["max_seconds"], "SCOPE_LIMIT_EXCEEDED",
                    f"范围准备超过 {limits['max_seconds']} 秒，重新准备可复用已完成的文件。")
            progress(counts)

        def excluded(rel):
            key = os.path.normcase(rel).replace("\\", "/")
            for node in selection.exclude:
                candidate = os.path.normcase(node.relative_path).replace("\\", "/")
                if key == candidate or (
                    node.kind == "DIRECTORY" and (not candidate or key.startswith(candidate + "/"))
                ):
                    return True
            return False

        def skip(reason):
            counts["excluded"] += 1
            counts["skipped_by_reason"][reason] = counts["skipped_by_reason"].get(reason, 0) + 1

        def file(path):
            nonlocal manifest_bytes
            key = path_key(path)
            if key in seen:
                return
            seen.add(key)
            counts["enumerated"] += 1
            require(counts["enumerated"] <= limits["max_files"], "SCOPE_LIMIT_EXCEEDED",
                    f"扫描文件数超过上限 {limits['max_files']}。")
            check()
            rel = path.relative_to(root).as_posix()
            if excluded(rel):
                skip("EXCLUDED_PATH")
                return
            info = self.inspect_metadata(path, root)
            require(stat.S_ISREG(info.st_mode), "INVALID_SCOPE")
            f = selection.filters
            if path.suffix.lower().lstrip(".") not in f.extensions:
                skip("UNSUPPORTED_FORMAT")
            elif info.st_size > limits["max_bytes"] or info.st_size < f.min_bytes:
                skip("BYTE_FILTER")
            elif (f.modified_from and info.st_mtime < f.modified_from.timestamp()) or (
                f.modified_before and info.st_mtime >= f.modified_before.timestamp()
            ):
                skip("MODIFIED_TIME_FILTER")
            else:
                counts["candidates"] += 1
                # Published catalog digests are provisional until the scoped consumer
                # verifies content through inspect_item. Never use an in-flight asset.
                saved = known.get(key)
                changed = change_time_ns(path, info)
                stamp = [info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino, changed]
                change_times[key] = changed
                catalog_match = (saved and len(saved) == 3 and saved[0] == stamp[:2]
                                 and changed is not None and changed <= saved[2])
                if saved and info.st_ino and changed is not None and (saved[0] == stamp or catalog_match):
                    relative = path.relative_to(root).as_posix()
                    normalized = os.path.normcase(relative).replace(chr(92), "/")
                    item = dict(manifest_item_id=item_id(normalized), relative_path=relative, path_key=normalized,
                                size=info.st_size, mtime_ns=info.st_mtime_ns, sha256=saved[1],
                                file_identity={"device": info.st_dev, "inode": info.st_ino}, state="HASHED_PENDING_DECODE")
                    item["hash_reused"] = True
                    counts["reused"] += 1
                else:
                    counts["originals_read"] += 1
                    item = self.hash_file(path, root, expected_root, limits["max_bytes"], check)
                require(
                    item["size"] == info.st_size
                    and item["mtime_ns"] == info.st_mtime_ns
                    and item["file_identity"] == {"device": info.st_dev, "inode": info.st_ino},
                    "CHANGED_DURING_READ",
                )
                manifest_bytes += len(canonical(item).encode("utf-8")) + 1
                require(manifest_bytes <= limits["max_manifest_bytes"], "SCOPE_LIMIT_EXCEEDED",
                    f"扫描清单字节数超过上限 {limits['max_manifest_bytes']}。")
                if record and (not saved or saved[0] != stamp):
                    record(key, stamp, item["sha256"])
                rows.append(item)
                counts["hashed"] += 1

        def directory(path, recursive, depth):
            if excluded(path.relative_to(root).as_posix() if path != root else ""):
                return
            require(depth <= limits["max_depth"], "SCOPE_LIMIT_EXCEEDED",
                    f"扫描目录深度超过上限 {limits['max_depth']}。")
            key = path_key(path)
            if key not in directories:
                directories.add(key)
                counts["directories"] += 1
            require(counts["directories"] <= limits["max_directories"], "SCOPE_LIMIT_EXCEEDED",
                    f"扫描目录数超过上限 {limits['max_directories']}。")
            check()
            for child in self.entries(root, path.relative_to(root)):
                check()
                # Count even excluded entries, without descending into excluded subtrees.
                info = child.lstat()
                if stat.S_ISDIR(info.st_mode):
                    child_key = path_key(child)
                    if child_key not in directories:
                        directories.add(child_key)
                        counts["directories"] += 1
                    require(counts["directories"] <= limits["max_directories"], "SCOPE_LIMIT_EXCEEDED",
                    f"扫描目录数超过上限 {limits['max_directories']}。")
                    if not excluded(child.relative_to(root).as_posix()):
                        self.inspect_metadata(child, root)
                        if recursive:
                            directory(child, True, depth + 1)
                else:
                    file(child)

        for node in selection.include:
            path = root / node.relative_path
            if excluded(node.relative_path):
                continue
            if node.kind == "DIRECTORY":
                directory(path, node.recursive, 0)
            else:
                file(path)
        check()
        for item in rows:
            path = root / item["relative_path"]
            info = self.inspect_metadata(path, root)
            require(change_time_ns(path, info) == change_times[path_key(path)], "CHANGED_DURING_READ")
            require((info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino) ==
                    (item["size"], item["mtime_ns"], item["file_identity"]["device"], item["file_identity"]["inode"]),
                    "CHANGED_DURING_READ")
            check()
        require(identity(root) == expected_root, "ROOT_POLICY_VIOLATION")
        rows.sort(key=lambda row: row["path_key"])
        return rows, counts
