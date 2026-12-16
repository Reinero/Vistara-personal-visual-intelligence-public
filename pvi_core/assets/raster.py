"""Read a bounded display image while retaining the identity and size of its source."""

import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic
from typing import Literal

from PIL import Image, UnidentifiedImageError

from pvi_core.assets.external_decode_cache import TAGGER_RASTER, decode_model_image, large_tagger_png_heap
from pvi_core.assets.jpeg_preview import (
    JPEG_HEADER_LIMIT,
    LARGE_JPEG_MAX_SOURCE_PIXELS,
    completed_progressive_scans,
    open_preview_source,
)
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError

RasterFormat = Literal["JPEG", "PNG", "WEBP", "TIFF", "BMP", "GIF", "ICO", "PSD", "PSB", "AVIF", "HEIC", "JPEG2000"]
MIME = {
    "JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "TIFF": "image/tiff",
    "BMP": "image/bmp", "GIF": "image/gif", "ICO": "image/x-icon", "AVIF": "image/avif",
    "HEIC": "image/heic", "JPEG2000": "image/jp2",
    "PSD": "image/vnd.adobe.photoshop", "PSB": "image/vnd.adobe.photoshop",
}
BROWSER_ORIGINAL_FORMATS = frozenset({"JPEG", "PNG", "WEBP", "BMP", "GIF", "ICO", "AVIF"})
EXTENSIONS = frozenset({"jpg", "jpeg", "jpe", "jfif", "png", "webp", "tif", "tiff", "bmp", "dib", "gif", "ico",
                        "psd", "psb", "avif", "heic", "heif", "jp2", "j2k", "jpc", "jpf", "jpx"})
MODEL_EDGE = 3072
MODEL_PIXELS = 40_000_000
INLINE_SOURCE_BYTES = 192 * 1024**2
_EXTERNAL = {"PSD": "PSD", "PSB": "PSB", "HEIC": "HEIC", "JPEG2000": "JP2"}
_FIRST_FRAME = frozenset({"TIFF", "GIF", "WEBP", "PSD", "PSB", "ICO", "HEIC", "AVIF"})

_SWAPPED = frozenset({"LeftTop", "RightTop", "RightBottom", "LeftBottom"})
_raster_slots = BoundedSemaphore(1)
_prediction_digest = ContextVar("prediction_digest", default=None)


def first_frame_supported(extension):
    return {"tif": "TIFF", "heif": "HEIC"}.get(extension, extension.upper()) in _FIRST_FRAME


@dataclass(frozen=True)
class DiskRaster:
    """Private, verified source snapshot owned by the caller's staging context."""

    path: Path
    size: int
    sha256: str


def source_size(raw):
    return raw.size if isinstance(raw, DiskRaster) else len(raw)


def source_digest(raw):
    if isinstance(raw, DiskRaster):
        return raw.sha256
    verified = _prediction_digest.get()
    if verified is not None and raw is verified[0]:
        return verified[1]
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def verified_prediction_digest(raw, expected):
    digest = source_digest(raw)
    require(digest == expected, "PREDICTION_INPUT_CHANGED")
    if not isinstance(raw, bytes):
        yield
        return
    # Immutable bytes can share one verified digest across this prediction's
    # inference input evidence and external decode lookup.
    token = _prediction_digest.set((raw, digest))
    try:
        yield
    finally:
        _prediction_digest.reset(token)


def animated_webp(raw):
    if isinstance(raw, DiskRaster):
        with raw.path.open("rb") as stream:
            header = stream.read(21)
    else:
        header = raw[:21]
    if not (len(header) == 21 and header[:4] == b"RIFF" and header[8:16] == b"WEBPVP8X" and header[20] & 2):
        return False
    # RIFF stores the container length excluding its first eight bytes.
    if int.from_bytes(header[4:8], "little") + 8 > source_size(raw):
        raise PVIError("IMAGE_DECODE_FAILED", "动画 WebP 文件不完整。", 422)
    return True


def _write_first_webp_frame(raw, destination):
    # Keep the animation canvas and blend flags so an offset or transparent frame
    # still renders as it would in the original. ImageMagick decodes all frames
    # before selecting [0] if it receives the full animation.
    invalid = "动画 WebP 首帧结构不完整。"
    with raw.path.open("rb") as source:
        header = source.read(30)
        end = int.from_bytes(header[4:8], "little") + 8
        if (len(header) != 30 or header[16:20] != b"\x0a\0\0\0"
                or not 30 <= end <= raw.size):
            raise PVIError("IMAGE_DECODE_FAILED", invalid, 422)
        flags = header[20] & ~0x04  # XMP is not needed for the rendered image.
        chunks = {}
        while source.tell() + 8 <= end:
            offset = source.tell()
            kind, length = struct.unpack("<4sI", source.read(8))
            padded = length + (length & 1)
            if offset + 8 + padded > end:
                raise PVIError("IMAGE_DECODE_FAILED", invalid, 422)
            if kind in (b"ICCP", b"ANIM", b"ANMF", b"EXIF"):
                chunks.setdefault(kind, (offset, 8 + padded))
            if b"ANMF" in chunks and (not flags & 0x08 or b"EXIF" in chunks):
                break
            source.seek(padded, os.SEEK_CUR)
        if (chunks.get(b"ANIM", (0, 0))[1] != 14
                or chunks.get(b"ANMF", (0, 0))[1] < 32):
            raise PVIError("IMAGE_DECODE_FAILED", invalid, 422)
        if b"EXIF" not in chunks:
            flags &= ~0x08

        riff_size = 22 + sum(size for _, size in chunks.values())
        with destination.open("xb") as output:
            output.write(b"RIFF" + struct.pack("<I", riff_size) + header[8:20]
                         + bytes([flags]) + header[21:])
            for offset, remaining in chunks.values():
                source.seek(offset)
                while remaining:
                    block = source.read(min(remaining, 1024**2))
                    if not block:
                        raise PVIError("IMAGE_DECODE_FAILED", invalid, 422)
                    output.write(block)
                    remaining -= len(block)


def raster_format(raw):
    if isinstance(raw, DiskRaster):
        with raw.path.open("rb") as stream:
            raw = stream.read(512)
    if raw.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "WEBP"
    if raw.startswith((b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")):
        return "TIFF"
    if raw.startswith(b"BM"):
        return "BMP"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if raw.startswith(b"\x00\x00\x01\x00"):
        return "ICO"
    if raw.startswith(b"8BPS\x00\x01"):
        return "PSD"
    if raw.startswith(b"8BPS\x00\x02"):
        return "PSB"
    if raw.startswith((b"\x00\x00\x00\x0cjP  \r\n\x87\n", b"\xff\x4f\xff\x51")):
        return "JPEG2000"
    if raw[4:8] == b"ftyp":
        brands = {raw[i:i + 4] for i in range(8, min(len(raw), int.from_bytes(raw[:4], "big"), 512), 4)}
        if brands & {b"avif", b"avis"}:
            return "AVIF"
        if brands & {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"}:
            return "HEIC"
    raise PVIError("IMAGE_DECODE_FAILED", "无法识别受支持的图片文件头。", 422)


def external_decoder_identity():
    binary = shutil.which("magick")
    if not binary:
        return None
    info = Path(binary).stat()
    return [info.st_size, info.st_mtime_ns]


def _write_psd_composite(raw, destination):
    """Pass only the embedded composite to the ordinary decoder, with its alpha hint."""
    with (raw.path.open("rb") if isinstance(raw, DiskRaster) else BytesIO(raw)) as source:
        end = source.seek(0, 2)
        source.seek(26)

        def length():
            value = source.read(4)
            if len(value) != 4:
                raise PVIError("IMAGE_DECODE_FAILED", "PSD 缺少有效的合成图。", 422)
            return int.from_bytes(value, "big")

        for _ in range(2):  # Color mode data and image resources, including the ICC profile.
            section = length()
            source.seek(section, 1)
        layer_start = source.tell()
        layer_bytes = length()
        merged_at = source.tell() + layer_bytes
        if not 0 < merged_at <= end - 2:
            raise PVIError("IMAGE_DECODE_FAILED", "PSD 缺少有效的合成图。", 422)
        marker = b""
        if layer_bytes:
            layer_info = length() if layer_bytes >= 4 else 0
            if 2 <= layer_info <= layer_bytes - 4:
                # Preserve the signed alpha flag without copying any layer records.
                count = int.from_bytes(source.read(2), "big", signed=True)
                marker = struct.pack(">IhI", 2, -1 if count < 0 else 0, 0)
            else:
                header = source.read(min(24, max(0, layer_bytes - 4)))
                tag = header[4:12]
                if tag in (b"8BIMMt16", b"8BIMMt32", b"8BIMMtrn"):
                    marker = struct.pack(">IhI", 2, -1, 0)
                elif tag in (b"8BIMLr16", b"8BIMLr32") and len(header) >= 18:
                    count = int.from_bytes(header[16:18], "big", signed=True)
                    marker = struct.pack(">IhI", 2, -1 if count < 0 else 0, 0)
                else:
                    marker = bytes(10)  # Empty layer info retains the decoder's channel-based alpha check.
        source.seek(0)
        with destination.open("xb") as output:
            remaining = layer_start
            while remaining:
                part = source.read(min(remaining, 1024**2))
                if not part:
                    raise PVIError("IMAGE_DECODE_FAILED", "PSD 文件结构不完整。", 422)
                output.write(part)
                remaining -= len(part)
            output.write(struct.pack(">I", len(marker)))
            output.write(marker)
            source.seek(merged_at)
            shutil.copyfileobj(source, output, length=1024**2)


def pixel_limit_error(size, source_limit, max_pixels):
    setting = "images.max_pixels" if source_limit == max_pixels else "大图解码器源像素上限"
    return PVIError("PIXEL_LIMIT_EXCEEDED", "图片超过大图源像素预算。", 422,
                    limit_pixels=source_limit, source_pixels=size[0] * size[1], limiting_settings=[setting])


def source_pixel_limit(max_pixels):
    return max_pixels if max_pixels < MODEL_PIXELS else LARGE_JPEG_MAX_SOURCE_PIXELS


_preview_guard = ContextVar("preview_guard", default=None)


@contextmanager
def preview_guard(guard):
    """Only leased desktop previews are interruptible. Model and import jobs are unchanged."""
    token = _preview_guard.set(guard)
    try:
        yield
    finally:
        _preview_guard.reset(token)


def _run_preview(command, guard, **options):
    guard()
    deadline = monotonic() + 90
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as child:
        try:
            while True:
                guard()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, 90)
                try:
                    output, _ = child.communicate(timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            child.kill()
            child.communicate()
            raise
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command)
        return output


def _convert(raw, fmt, edge, max_pixels, known_size, *, source_limit=None, lossless_webp=False):
    if source_limit is None:
        source_limit = source_pixel_limit(max_pixels)
    if known_size and known_size[0] * known_size[1] > source_limit:
        raise pixel_limit_error(known_size, source_limit, max_pixels)
    binary = shutil.which("magick")
    if not binary:
        raise PVIError("RASTER_DECODER_UNAVAILABLE", "此格式或大图需要本机 ImageMagick。", 503)
    with _raster_slots, tempfile.TemporaryDirectory(prefix="pvi-raster-") as folder, ExitStack() as resources:
        directory = Path(folder)
        if fmt == "PSD":
            path = directory / "composite"
            _write_psd_composite(raw, path)
        elif fmt == "WEBP" and isinstance(raw, DiskRaster) and animated_webp(raw):
            path = directory / "first-frame.webp"
            _write_first_webp_frame(raw, path)
        elif isinstance(raw, DiskRaster):
            path = raw.path
        else:
            path = directory / "source"
            path.write_bytes(raw)
        coder = _EXTERNAL.get(fmt, fmt)
        # Use a private filename and an allowlisted reader. Disable external delegates.
        (directory / "policy.xml").write_text(
            '<policymap><policy domain="delegate" rights="none" pattern="*"/>'
            '<policy domain="filter" rights="none" pattern="*"/></policymap>', encoding="ascii"
        )
        environment = {**os.environ, "MAGICK_TEMPORARY_PATH": folder, "MAGICK_CONFIGURE_PATH": folder}
        map_limit = "512MiB"
        if fmt == "JPEG" and known_size and 32_000_000 <= known_size[0] * known_size[1] <= MODEL_PIXELS:
            # A Q16-HDRI pixel cache can exceed the default mapping at this
            # size. Random disk reads during resizing then dominate a scan.
            import psutil

            if psutil.virtual_memory().available >= 2 * 1024**3:
                map_limit = "1024MiB"
        limits = ["-limit", "memory", "192MiB", "-limit", "map", map_limit, "-limit", "disk", "8GiB",
                  "-limit", "width", "65535", "-limit", "height", "65535", "-limit", "thread", "2"]
        source = f"{coder}:{path}[0]"

        def run(args):
            try:
                guard = _preview_guard.get()
                if guard is not None:
                    return _run_preview([binary, *args], guard, env=environment,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                return subprocess.run(
                    [binary, *args], env=environment, check=True, capture_output=True, timeout=90,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                ).stdout
            except subprocess.TimeoutExpired as exc:
                raise PVIError("RASTER_DECODE_TIMEOUT", "大图解码超时。", 422) from exc
            except (OSError, subprocess.CalledProcessError) as exc:
                raise PVIError("IMAGE_DECODE_FAILED", "无法在资源预算内读取图片。", 422) from exc

        if known_size is None:
            try:
                width, height, orientation = run(
                    ["identify", *limits, "-ping", "-format", "%w %h %[orientation]", source]
                ).decode("ascii").split()
                known_size = int(width), int(height)
                if orientation in _SWAPPED:
                    known_size = known_size[::-1]
            except (ValueError, UnicodeError) as exc:
                raise PVIError("IMAGE_DECODE_FAILED", "无法读取原图尺寸。", 422) from exc
        source_pixels = known_size[0] * known_size[1]
        if not 0 < source_pixels <= source_limit:
            raise pixel_limit_error(known_size, source_limit, max_pixels)
        if fmt == "PNG" and TAGGER_RASTER.get() and max(known_size) ** 2 > MODEL_PIXELS:
            if resources.enter_context(large_tagger_png_heap()):
                limits[2] = "2048MiB"
        scale = min(1, edge / max(known_size), (max_pixels / source_pixels) ** 0.5)
        long_edge = max(1, int(max(known_size) * scale))
        output = (["-define", "webp:lossless=true", "-define", "webp:method=0",
                   "-define", "webp:exact=true", "WEBP:-"] if lossless_webp else ["PNG:-"])
        rendered = run([
            *limits, source, "-filter", "Lanczos" if lossless_webp else "Triangle",
            "-resize", f"{long_edge}x{long_edge}>", "-auto-orient", "-colorspace", "sRGB",
            "-depth", "8", "-strip", *output,
        ])
        return rendered, known_size


def psd_display_composite(raw, max_encoded_bytes):
    """Read the embedded merged image, using native-sized pixels where budgets allow."""
    if raster_format(raw) != "PSD":
        raise PVIError("MEDIA_DESCRIPTION_INVALID", "此媒体不是 PSD。", 422)
    from pvi_core.assets.adapters.psd_merged import read_rgb_composite

    try:
        with (raw.path.open("rb") if isinstance(raw, DiskRaster) else BytesIO(raw)) as source:
            image = read_rgb_composite(source, 8192, 24_000_000)
        if image is not None:
            with image:
                for limit in (24_000_000, 14_000_000):
                    if image.width * image.height > limit:
                        scale = (limit / (image.width * image.height)) ** 0.5
                        image.thumbnail((int(image.width * scale), int(image.height * scale)), Image.Resampling.LANCZOS)
                    with BytesIO() as output:
                        image.save(output, "WEBP", lossless=True, method=0, exact=True,
                                   icc_profile=image.info.get("icc_profile", b""))
                        if output.tell() <= max_encoded_bytes:
                            return output.getvalue()
            raise PVIError("MEDIA_RESOURCE_LIMIT", "PSD 高清合成图超过传输预算。", 422)
    except (OSError, ValueError, MemoryError):
        pass

    for edge, pixels in ((8192, 24_000_000), (5120, 14_000_000)):
        encoded, _ = _convert(raw, "PSD", edge, pixels, None,
                              source_limit=64_000_000, lossless_webp=True)
        if len(encoded) <= max_encoded_bytes:
            return encoded
    raise PVIError("MEDIA_RESOURCE_LIMIT", "PSD 高清合成图超过传输预算。", 422)


@contextmanager
def raster_source(raw, max_pixels, edge, *, analysis=False):
    """Yield the representative image, source format, and original size for reduced decodes."""
    fmt = raster_format(raw)
    if fmt == "WEBP":
        animated_webp(raw)
    with ExitStack() as stack:
        size = None
        if not isinstance(raw, DiskRaster) and fmt not in {"PSD", "PSB", "HEIC"}:
            try:
                image, original = stack.enter_context(open_preview_source(raw, max_pixels, edge))
            except (Image.DecompressionBombError, Image.DecompressionBombWarning, UnidentifiedImageError):
                pass
            else:
                frames = getattr(image, "n_frames", 1)
                if frames != 1 and fmt not in _FIRST_FRAME:
                    raise PVIError("ANIMATED_IMAGE_UNSUPPORTED", "此动画图片格式尚不支持入库。", 422)
                if image.width * image.height <= max_pixels and (
                    not analysis or max(image.size) ** 2 <= MODEL_PIXELS
                ):
                    if fmt == "JPEG" and image.info.get("progressive") and not raw.endswith(b"\xff\xd9"):
                        start = image.fp.tell()
                        try:
                            image.load()
                        except OSError as exc:
                            if "image file is truncated" not in str(exc):
                                raise
                            prefix = completed_progressive_scans(raw, start, image.layer)
                            if prefix is None:
                                raise
                            image = stack.enter_context(Image.open(BytesIO(prefix)))
                            image.load()
                    yield image, fmt, original
                    return
                size = image.size
                if image.getexif().get(274) in {5, 6, 7, 8}:
                    size = size[::-1]
        if isinstance(raw, DiskRaster) and fmt == "JPEG" and not analysis:
            with raw.path.open("rb") as stream:
                header = stream.read(JPEG_HEADER_LIMIT)
                stream.seek(0)
                with open_preview_source(header, max_pixels, edge, stream=stream) as (image, original):
                    if image is not None:
                        yield image, fmt, original
                        return
        rendered, size = decode_model_image(_convert, raw, fmt, edge, max_pixels, size, source_digest)
        image = stack.enter_context(Image.open(BytesIO(rendered)))
        if image.width * image.height > max_pixels or max(image.size) > edge:
            raise PVIError("IMAGE_DECODE_FAILED", "派生图尺寸超出预算。", 422)
        yield image, fmt, size


@contextmanager
def model_source(raw, *, edge=MODEL_EDGE):
    if not isinstance(raw, DiskRaster) and len(raw) > INLINE_SOURCE_BYTES:
        raise PVIError("PREDICTION_INPUT_UNSUPPORTED", "图片文件超过模型输入字节上限。", 422)
    with raster_source(raw, MODEL_PIXELS, edge, analysis=True) as (source, _, original):
        yield source, original
