"""Read a library original with identity and content verification."""

import errno
import hashlib
import os
import stat

from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link, path_key


def source_binding_stamp(path):
    from pvi_core.assets.adapters.scope_files import change_time_ns

    if has_link(path):
        raise PVIError("ROOT_POLICY_VIOLATION", "原图路径包含链接", 409)
    info = path.stat()
    changed = change_time_ns(path, info)
    if changed is None:
        raise PVIError("FILE_IDENTITY_UNAVAILABLE", "无法核实原图变更时间", 409)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def stream_verified_source(path, root, maximum, *, expected=None, output=None, guard=lambda: None):
    from pvi_core.assets.adapters.scope_files import directory_guard, final_path

    if has_link(path) or not path.resolve().is_relative_to(root.resolve()):
        raise PVIError("PATH_OUTSIDE_LIBRARY", "文件不再属于登记目录。", 409)

    def stamp(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    try:
        with directory_guard(path.parent), path.open("rb") as stream:
            opened = final_path(stream)
            if path_key(opened) != path_key(path) or not opened.is_relative_to(root.resolve()):
                raise PVIError("PATH_OUTSIDE_LIBRARY", "文件不再属于登记目录。", 409)
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise PVIError("UNSUPPORTED_FILE", "Only regular files are supported", 422)
            if before.st_size > maximum:
                raise PVIError("FILE_TOO_LARGE", "文件超过当前处理阶段的源文件限额。", 422,
                               size_bytes=before.st_size)
            digest, count = hashlib.sha256(), 0
            for part in iter(lambda: stream.read(1024 * 1024), b""):
                guard()
                count += len(part)
                if count > maximum:
                    raise PVIError("FILE_TOO_LARGE", "文件超过当前处理阶段的源文件限额。", 422,
                                   size_bytes=os.fstat(stream.fileno()).st_size)
                digest.update(part)
                if output is not None:
                    output.write(part)
            after = os.fstat(stream.fileno())
            if count != before.st_size or not stamp(before) == stamp(after) == stamp(path.stat()):
                raise PVIError("CHANGED_DURING_READ", "文件读取时发生变化，请重新入库。", 409)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise PVIError("DISK_FULL", "没有足够的空间暂存源文件。", 507) from exc
        raise PVIError("ASSET_FILE_MISSING", "Original file is not readable", 404) from exc
    sha = digest.hexdigest()
    if expected is not None and sha != expected:
        raise PVIError("ASSET_CONTENT_CHANGED", "原图内容变化，请重新入库。", 409)
    return after, sha
