import errno
import hashlib
import io
import os
import stat
import warnings
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from pvi_core.assets.public import ImageInfo
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import check_case_sensitive, has_link


def path_key(path: Path) -> str:
    return os.path.normcase(str(path.absolute()))


class LocalImageFiles:
    def verify_root_mapping(self, snapshot, target_root):
        from pvi_core.assets.adapters.path_recovery import verify_mapping

        return verify_mapping(self, snapshot, target_root)

    def __init__(self, data_dir: Path, limits, display_cache_bytes=8 * 1024**3):
        self.data_dir, self.limits = data_dir, limits
        from pvi_core.assets.adapters.renditions import RenditionFiles

        self.renditions = RenditionFiles(data_dir, limits, display_cache_bytes)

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

    def walk(self, root: Path):
        self.validate_root(str(root))
        errors = []
        for base, dirs, files in os.walk(root, followlinks=False, onerror=errors.append):
            safe = []
            for name in dirs:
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
                p = Path(base) / name
                try:
                    file_stat = p.lstat()
                    if not p.is_symlink() and not (getattr(file_stat, "st_file_attributes", 0) & 0x400):
                        yield p
                except OSError as exc:
                    errors.append(exc)
        if errors:
            raise PVIError(
                "DIRECTORY_ENUMERATION_INCOMPLETE",
                "One or more directories could not be enumerated",
                422,
                error_count=len(errors),
            )

    def snapshot(self, path: Path, root: Path) -> tuple[bytes, os.stat_result]:
        if has_link(path) or not path.resolve().is_relative_to(root.resolve()):
            raise PVIError("PATH_OUTSIDE_LIBRARY", "File no longer belongs to the registered directory", 409)
        try:
            with path.open("rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise PVIError("UNSUPPORTED_FILE", "Only regular files are supported", 422)
                if before.st_size > self.limits.max_bytes:
                    raise PVIError("FILE_TOO_LARGE", "File exceeds the configured byte limit", 422)
                data = stream.read(self.limits.max_bytes + 1)
                after = os.fstat(stream.fileno())
            current = path.stat()
        except OSError as exc:
            raise PVIError("ASSET_FILE_MISSING", "Original file is not readable", 404) from exc
        if len(data) > self.limits.max_bytes:
            raise PVIError("FILE_TOO_LARGE", "File exceeds the configured byte limit", 422)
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

    def inspect(self, path: Path, root: Path) -> ImageInfo:
        data, info = self.snapshot(path, root)
        return self.inspect_bytes(data, info)

    def inspect_bytes(self, data, info, limits=None):
        """Decode and derive metadata from the exact already-verified byte snapshot."""
        from pvi_core.platform.config import ImagesConfig

        limits = self.limits if limits is None else ImagesConfig.model_validate(limits)
        digest = hashlib.sha256(data).hexdigest()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as image:
                    if image.format not in {"JPEG", "PNG", "WEBP"}:
                        raise PVIError(
                            "UNSUPPORTED_FORMAT", "Only static JPEG, PNG and WebP are supported", 422
                        )
                    if getattr(image, "n_frames", 1) != 1:
                        raise PVIError(
                            "ANIMATED_IMAGE_UNSUPPORTED",
                            "Animated or multi-page images are not supported",
                            422,
                        )
                    if image.width * image.height > limits.max_pixels:
                        raise PVIError(
                            "PIXEL_LIMIT_EXCEEDED", "Image exceeds the configured pixel limit", 422
                        )
                    fmt = image.format
                    display = ImageOps.exif_transpose(image)
                    display.load()
                    w, h = display.size
                    # 64-bit dHash is a near-duplicate candidate only, never asset identity.
                    gray = display.convert("L").resize((9, 8))
                    pixels = gray.tobytes()
                    bits = sum(
                        int(pixels[y * 9 + x] > pixels[y * 9 + x + 1]) << (y * 8 + x)
                        for y in range(8)
                        for x in range(8)
                    )
                    thumb = (
                        display.convert("RGBA")
                        if "A" in display.getbands() or "transparency" in display.info
                        else display.convert("RGB")
                    )
                    thumb.thumbnail((limits.thumbnail_size,) * 2, Image.Resampling.LANCZOS)
                    ref = f"thumb-v1-{limits.thumbnail_size}/{digest}.png"
                    destination = self.data_dir / "thumbnails" / ref
                    from pvi_core.assets.adapters.scope_files import directory_guard

                    try:
                        with directory_guard(self.data_dir):
                            (self.data_dir / "thumbnails").mkdir(exist_ok=True)
                        with directory_guard(self.data_dir / "thumbnails"):
                            destination.parent.mkdir(exist_ok=True)
                        with directory_guard(destination.parent):
                            if not destination.exists():
                                temporary = destination.with_suffix(f".{uid()}.tmp")
                                created = False
                                try:
                                    with temporary.open("xb") as stream:
                                        created = True
                                        thumb.save(stream, format="PNG")
                                    os.replace(temporary, destination)
                                finally:
                                    if created:
                                        temporary.unlink(missing_ok=True)
                    except OSError as exc:
                        code = "DISK_FULL" if exc.errno == errno.ENOSPC else "CACHE_STORAGE_INVALID"
                        raise PVIError(
                            code, "Thumbnail cache could not be written", 507 if code == "DISK_FULL" else 409
                        ) from exc
                    try:
                        self.renditions.generate_image(display, digest, "fit1600")
                    except (PVIError, OSError, ValueError):
                        # Optional screen cache must not roll back a valid catalog import.
                        # Missing/corrupt readiness is exposed and recoverable via prepare.
                        pass
                    return ImageInfo(digest, fmt, w, h, f"{bits:016x}", info.st_size, info.st_mtime_ns, ref)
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

    def thumbnail(self, ref):
        root = (self.data_dir / "thumbnails").resolve()
        path = (root / ref).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise PVIError("THUMBNAIL_NOT_READY", "Thumbnail unavailable", 404)
        return path.read_bytes()
