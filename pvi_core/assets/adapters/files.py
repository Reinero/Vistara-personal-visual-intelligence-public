import errno
import hashlib
import io
import os
import stat
import tempfile
import warnings
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from pvi_core.assets.jpeg_preview import LARGE_JPEG_MAX_SOURCE_PIXELS
from pvi_core.assets.public import ImageInfo
from pvi_core.assets.raster import (
    INLINE_SOURCE_BYTES,
    MODEL_PIXELS,
    DiskRaster,
    raster_source,
    source_digest,
    source_size,
)
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import check_case_sensitive, has_link, path_key


class LocalImageFiles:
    def verify_root_mapping(self, snapshot, target_root, *, max_seconds=None, pin_files=True, evidence=None):
        from pvi_core.assets.adapters.path_recovery import verify_mapping

        return verify_mapping(self, snapshot, target_root, max_seconds=max_seconds, pin_files=pin_files, evidence=evidence)

    def __init__(self, data_dir: Path, limits, display_cache_bytes=1024**3, stages=None, *, digikam_settings=None):
        from pvi_core.platform.config import ImageStageBudgets

        self.data_dir, self.limits = data_dir, limits
        self.digikam_settings = digikam_settings
        self.digikam = None
        self.stages = stages or ImageStageBudgets()
        from pvi_core.assets.adapters.renditions import RenditionFiles

        self.renditions = RenditionFiles(data_dir, limits, display_cache_bytes)

    def digikam_source(self):
        return self.digikam or (self.digikam_settings.adapter() if self.digikam_settings else None)

    def rendition_recipe(self, name):
        from pvi_core.assets.adapters.renditions import recipe

        return recipe(name)

    def rendition_metadata(self, sha, name):
        return self.renditions.metadata(sha, name)

    def rendition_content(self, sha, name):
        return self.renditions.read(sha, name)

    def generate_rendition(self, raw, sha, name, guard):
        return self.renditions.generate(raw, sha, name, guard)

    def validate_root(self, root: str) -> Path:
        p = Path(root).expanduser()
        if not p.is_absolute() or str(p).startswith("\\\\") or has_link(p):
            raise PVIError("INVALID_LIBRARY_ROOT", "Use an absolute local directory without links", 422)
        p = p.resolve()
        if not p.is_dir() or p.is_relative_to(self.data_dir) or self.data_dir.is_relative_to(p):
            raise PVIError(
                "INVALID_LIBRARY_ROOT", "Source directory must exist and be separate from data_dir", 422
            )
        check_case_sensitive(p)
        return p

    def walk(self, root: Path, *, with_stat=False, stopping=None):
        if stopping is not None and stopping.is_set():
            return
        self.validate_root(str(root))
        errors = []
        for base, dirs, files in os.walk(root, followlinks=False, onerror=errors.append):
            if stopping is not None and stopping.is_set():
                return
            safe = []
            for name in dirs:
                if stopping is not None and stopping.is_set():
                    return
                p = Path(base) / name
                if has_link(p):
                    continue
                try:
                    check_case_sensitive(p)
                    safe.append(name)
                except PVIError as exc:
                    errors.append(exc)
            dirs[:] = sorted(safe)
            for name in sorted(files):
                if stopping is not None and stopping.is_set():
                    return
                p = Path(base) / name
                try:
                    file_stat = p.lstat()
                    if not stat.S_ISLNK(file_stat.st_mode) and not (getattr(file_stat, "st_file_attributes", 0) & 0x400):
                        yield (p, file_stat) if with_stat else p
                except OSError as exc:
                    errors.append(exc)
        if errors:
            raise PVIError(
                "DIRECTORY_ENUMERATION_INCOMPLETE",
                "One or more directories could not be enumerated",
                422,
                error_count=len(errors),
            )

    def source_limit(self, stage, limits=None):
        inline = (limits or self.limits).max_bytes
        stage_limit = getattr(self.stages, stage + "_source_bytes")
        return stage_limit if inline == INLINE_SOURCE_BYTES else min(inline, stage_limit)

    def source_budget(self, stage):
        maximum = self.source_limit(stage)
        stage_key = stage + "_source_bytes"
        settings = []
        if getattr(self.stages, stage_key) == maximum:
            settings.append("image_stages." + stage_key)
        if self.limits.max_bytes != INLINE_SOURCE_BYTES and self.limits.max_bytes == maximum:
            settings.append("images.max_bytes")
        return {"limit_bytes": maximum, "limiting_settings": settings}

    def stream_source(self, path, root, maximum, *, expected=None, output=None, guard=lambda: None):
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

    @contextmanager
    def processing_input(self, path, root, stage, *, expected=None):
        maximum = self.source_limit(stage)
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise PVIError("ASSET_FILE_MISSING", "Original file is not readable", 404) from exc
        if size > maximum:
            raise PVIError("FILE_TOO_LARGE", "文件超过当前处理阶段的源文件限额。", 422,
                           size_bytes=size)
        if size <= INLINE_SOURCE_BYTES:
            try:
                raw, info = self.snapshot(path, root)
            except PVIError as exc:
                if exc.code == "FILE_TOO_LARGE":
                    inline = min(INLINE_SOURCE_BYTES, self.limits.max_bytes)
                    setting = "images.max_bytes" if inline < INLINE_SOURCE_BYTES else "内存读取安全边界"
                    exc.details.update(limit_bytes=inline, limiting_settings=[setting])
                raise
            if len(raw) > maximum:
                raise PVIError("FILE_TOO_LARGE", "文件超过当前处理阶段的源文件限额。", 422,
                               size_bytes=len(raw))
            if expected is not None and hashlib.sha256(raw).hexdigest() != expected:
                raise PVIError("ASSET_CONTENT_CHANGED", "原图内容变化，请重新入库。", 409)
            yield raw, info
            return
        with tempfile.TemporaryDirectory(prefix="pvi-source-", dir=self.data_dir) as folder:
            target = Path(folder) / "snapshot"
            with target.open("xb") as output:
                info, sha = self.stream_source(path, root, maximum, expected=expected, output=output)
            yield DiskRaster(target, info.st_size, sha), info

    def snapshot(self, path: Path, root: Path) -> tuple[bytes, os.stat_result]:
        if has_link(path) or not path.resolve().is_relative_to(root.resolve()):
            raise PVIError("PATH_OUTSIDE_LIBRARY", "File no longer belongs to the registered directory", 409)
        try:
            with path.open("rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise PVIError("UNSUPPORTED_FILE", "Only regular files are supported", 422)
                if before.st_size > min(INLINE_SOURCE_BYTES, self.limits.max_bytes):
                    raise PVIError("FILE_TOO_LARGE", "File exceeds the configured byte limit", 422,
                                   size_bytes=before.st_size)
                data = stream.read(before.st_size + 1)
                after = os.fstat(stream.fileno())
            current = path.stat()
        except OSError as exc:
            raise PVIError("ASSET_FILE_MISSING", "Original file is not readable", 404) from exc
        if len(data) > min(INLINE_SOURCE_BYTES, self.limits.max_bytes):
            raise PVIError("FILE_TOO_LARGE", "File exceeds the configured byte limit", 422,
                           size_bytes=len(data))
        if (before.st_size, before.st_mtime_ns, before.st_ino) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ino,
        ) or (current.st_size, current.st_mtime_ns, current.st_ino) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ino,
        ):
            raise PVIError("CHANGED_DURING_READ", "File changed during snapshot; scan again", 409)
        return data, after

    def inspect(self, path: Path, root: Path, *, warm_display=True, defer_thumbnail=False,
                existing_thumbnail=None) -> ImageInfo:
        limits = self.limits.model_copy(update={"max_bytes": self.source_limit("ingest")})
        with self.processing_input(path, root, "ingest") as (data, info):
            if existing_thumbnail is None:
                return self.inspect_bytes(data, info, limits, warm_display=warm_display,
                                          defer_thumbnail=defer_thumbnail)
            return self.inspect_verified(data, info, limits, digest=source_digest(data),
                                         existing_thumbnail=existing_thumbnail, warm_display=warm_display,
                                         defer_thumbnail=defer_thumbnail)

    def inspect_verified(self, data, info, limits, *, digest, existing_thumbnail, check=lambda _: None,
                         warm_display=True, defer_thumbnail=False):
        from pvi_core.platform.config import ImagesConfig

        limits = self.limits if limits is None else ImagesConfig.model_validate(limits)
        if source_size(data) > limits.max_bytes:
            raise PVIError("FILE_TOO_LARGE", "File exceeds the configured byte limit", 422)
        repair_thumbnail = False
        if existing_thumbnail is not None:
            row = existing_thumbnail(digest)
            prefix = f"thumb-v1-{limits.thumbnail_size}/{digest}"
            formats = {f"{prefix}.png": "PNG", f"{prefix}.webp": "WEBP"}
            max_source_pixels = (limits.max_pixels if limits.max_pixels < MODEL_PIXELS
                                 else LARGE_JPEG_MAX_SOURCE_PIXELS)
            if (row and row["thumbnail_ref"] in formats and row["phash"]
                    and 0 < row["width"] * row["height"] <= max_source_pixels):
                ref = row["thumbnail_ref"]
                try:
                    with Image.open(io.BytesIO(self.thumbnail(ref))) as thumb:
                        valid = thumb.format == formats[ref] and max(thumb.size) <= limits.thumbnail_size
                        if valid:
                            thumb.load()
                except (PVIError, OSError, ValueError, Image.DecompressionBombError):
                    valid = False
                if valid:
                    if warm_display and self.renditions.needs_repair(digest, "fit1600"):
                        check(0)
                        try:
                            self.renditions.generate(data, digest, "fit1600", lambda: check(0))
                        except (PVIError, OSError, ValueError):
                            # Defer optional artwork; a cancellation still escapes here.
                            check(0)
                    return ImageInfo(digest, row["format"], row["width"], row["height"], row["phash"],
                                     info.st_size, info.st_mtime_ns, ref)
                repair_thumbnail = True
        return self.inspect_bytes(data, info, limits, warm_display=warm_display, defer_thumbnail=defer_thumbnail,
                                  verified_digest=digest, repair_thumbnail=repair_thumbnail)

    def inspect_bytes(self, data, info, limits=None, *, warm_display=True, defer_thumbnail=False,
                      verified_digest=None, repair_thumbnail=False, rebuild_ref=None):
        """Decode and derive metadata from the exact already-verified byte snapshot."""
        from pvi_core.platform.config import ImagesConfig

        limits = self.limits if limits is None else ImagesConfig.model_validate(limits)
        if source_size(data) > limits.max_bytes:
            raise PVIError("FILE_TOO_LARGE", "File exceeds the configured byte limit", 422)
        digest = verified_digest or source_digest(data)
        edge = max(limits.thumbnail_size, 1600) if warm_display else limits.thumbnail_size
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with raster_source(data, limits.max_pixels, edge) as (image, fmt, original_size):
                    display = ImageOps.exif_transpose(image)
                    display.load()
                    w, h = original_size or display.size
                    # 64-bit dHash is a near-duplicate candidate only, never asset identity.
                    gray = display.convert("L").resize((9, 8))
                    pixels = gray.tobytes()
                    bits = sum(
                        int(pixels[y * 9 + x] > pixels[y * 9 + x + 1]) << (y * 8 + x)
                        for y in range(8)
                        for x in range(8)
                    )
                    ref = None
                    thumbnail_written = False
                    if rebuild_ref is None and fmt in {"JPEG", "PNG", "WEBP"}:
                        digikam = self.digikam_source()
                        if digikam is not None:
                            orientation = image.getexif().get(274, 1)
                            if orientation in range(1, 9):
                                ref = digikam.reference(data, info, digest, orientation, (w, h), limits.thumbnail_size)
                    if ref is None:
                        thumb = (
                            display.convert("RGBA")
                            if "A" in display.getbands() or "transparency" in display.info
                            else display.convert("RGB")
                        )
                        thumb.thumbnail((limits.thumbnail_size,) * 2, Image.Resampling.LANCZOS)
                        ref = rebuild_ref or f"thumb-v1-{limits.thumbnail_size}/{digest}.png"
                        encoded = None
                        compact_ref = ref[:-4] + ".webp"
                        if rebuild_ref is None and not defer_thumbnail and (not warm_display or (self.data_dir / "thumbnails" / compact_ref).is_file()):
                            png = io.BytesIO()
                            thumb.save(png, format="PNG", compress_level=1)
                            encoded = png.getvalue()
                            webp = io.BytesIO()
                            thumb.save(webp, format="WEBP", lossless=True, exact=True, method=3,
                                       icc_profile=thumb.info.get("icc_profile", b""))
                            if webp.tell() < len(encoded):
                                encoded = webp.getvalue()
                                ref = compact_ref
                        destination = self.data_dir / "thumbnails" / ref
                        from pvi_core.assets.adapters.scope_files import directory_guard

                        try:
                            with directory_guard(self.data_dir):
                                (self.data_dir / "thumbnails").mkdir(exist_ok=True)
                            with directory_guard(self.data_dir / "thumbnails"):
                                destination.parent.mkdir(exist_ok=True)
                            with directory_guard(destination.parent):
                                if has_link(destination):
                                    raise PVIError("CACHE_STORAGE_INVALID", "缩略图路径异常。", 409)
                                if not destination.exists() or repair_thumbnail:
                                    temporary = destination.with_suffix(f".{uid()}.tmp")
                                    created = False
                                    try:
                                        with temporary.open("xb") as stream:
                                            created = True
                                            if encoded is None:
                                                thumb.save(stream, format="PNG", compress_level=1)
                                            else:
                                                stream.write(encoded)
                                        if os.name == "nt" and not repair_thumbnail:
                                            try:
                                                os.rename(temporary, destination)
                                                thumbnail_written = True
                                            except (FileExistsError, PermissionError):
                                                # Another scanner published the same digest first.
                                                if has_link(destination) or not destination.is_file():
                                                    raise
                                        else:
                                            os.replace(temporary, destination)
                                            thumbnail_written = True
                                    finally:
                                        if created:
                                            temporary.unlink(missing_ok=True)
                        except OSError as exc:
                            code = "DISK_FULL" if exc.errno == errno.ENOSPC else "CACHE_STORAGE_INVALID"
                            raise PVIError(
                                code, "Thumbnail cache could not be written", 507 if code == "DISK_FULL" else 409
                            ) from exc
                    if warm_display:
                        try:
                            self.renditions.generate_image(display, digest, "fit1600")
                        except (PVIError, OSError, ValueError):
                            # The optional screen cache is recoverable via prepare.
                            pass
                    return ImageInfo(digest, fmt, w, h, f"{bits:016x}", info.st_size, info.st_mtime_ns, ref,
                                     thumbnail_written)
        except PVIError:
            raise
        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise PVIError("DISK_FULL", "Thumbnail storage is full", 507) from exc
            raise PVIError("IMAGE_DECODE_FAILED", "Image could not be safely decoded", 422) from exc

    def content(self, path, root, sha256):
        data, _ = self.snapshot(path, root)
        if hashlib.sha256(data).hexdigest() != sha256:
            raise PVIError("ASSET_CONTENT_CHANGED", "File bytes changed; rescan before opening", 409)
        return data

    def rebuild_digikam_thumbnail(self, ref, path, root, expected):
        from pvi_core.assets.adapters.digikam_thumbnails import REF

        match = REF.fullmatch(ref)
        if not match or match[2] != expected or not 64 <= int(match[1]) <= 2048:
            raise PVIError("THUMBNAIL_NOT_READY", "Thumbnail unavailable", 404)
        limits = self.limits.model_copy(
            update={"max_bytes": self.source_limit("ingest"), "thumbnail_size": int(match[1])}
        )
        with self.processing_input(path, root, "ingest", expected=expected) as (raw, info):
            self.inspect_bytes(raw, info, limits, warm_display=False, rebuild_ref=ref)
        return self.thumbnail(ref)

    def thumbnail(self, ref):
        root = self.data_dir / "thumbnails"
        path = root / ref
        if not path.is_relative_to(root) or ".." in path.parts:
            raise PVIError("THUMBNAIL_NOT_READY", "Thumbnail unavailable", 404)
        try:
            safe = root.resolve() == root and path.resolve() == path
        except (OSError, RuntimeError):
            safe = False
        if not safe:
            raise PVIError("THUMBNAIL_NOT_READY", "Thumbnail unavailable", 404)
        try:
            return path.read_bytes()
        except FileNotFoundError:
            from pvi_core.assets.adapters.digikam_thumbnails import REF

            digikam = self.digikam_source() if REF.fullmatch(ref) else None
            if digikam is not None and (raw := digikam.read(ref)) is not None:
                return raw
            if match := REF.fullmatch(ref):
                local_ref = f"thumb-v1-{match[1]}/{match[2]}.png"
                try:
                    return self.thumbnail(local_ref)
                except PVIError as exc:
                    if exc.code != "THUMBNAIL_NOT_READY":
                        raise
            # A live compaction may have switched a PNG reference after this read began.
            alternative = path.with_suffix(".webp")
            if path.suffix == ".png" and alternative.resolve() == alternative and alternative.is_file():
                return alternative.read_bytes()
            raise PVIError("THUMBNAIL_NOT_READY", "Thumbnail unavailable", 404) from None
