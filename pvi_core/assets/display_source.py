"""Display-only, bounded fallback for exceptionally large baseline JPEG snapshots."""
import io
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, JpegImagePlugin

from pvi_core.assets.jpeg_preview import JPEG_HEADER_LIMIT, LARGE_JPEG_MAX_SOURCE_PIXELS, _baseline_size
from pvi_core.assets.raster import DiskRaster, MODEL_PIXELS, _preview_guard, _raster_slots, _run_preview, raster_source
from pvi_core.kernel.types import PVIError

EXTERNAL_MAX = 600_000_000


def _check_scan(stream, remaining):
    # Only byte stuffing and restart markers may interrupt the single scan.
    # Keep a split marker across reads and check the final EOI separately.
    carry = b""
    guard = _preview_guard.get()
    while remaining > 0:
        if guard:
            guard()
        chunk = stream.read(min(1024 * 1024, remaining))
        if not chunk:
            raise PVIError("IMAGE_DECODE_FAILED", "Incomplete JPEG", 422, reason="JPEG_TRUNCATED")
        remaining -= len(chunk)
        data = carry + chunk
        if re.search(rb"\xff[^\x00\xd0-\xd7\xff]", data):
            raise PVIError("IMAGE_DECODE_FAILED", "Unexpected scan marker", 422, reason="JPEG_MULTISCAN")
        carry = data[-1:] if data.endswith(b"\xff") else b""
    if remaining or stream.read(3) != b"\xff\xd9":
        raise PVIError("IMAGE_DECODE_FAILED", "Incomplete JPEG", 422, reason="JPEG_TRUNCATED")


@contextmanager
def display_source(raw, max_pixels, edge):
    size = None
    if isinstance(raw, DiskRaster):
        with raw.path.open("rb") as stream:
            if stream.read(2) == b"\xff\xd8":
                stream.seek(0)
                size = _baseline_size(stream.read(JPEG_HEADER_LIMIT))
    else:
        size = _baseline_size(raw)
    if not size or size[0] * size[1] <= LARGE_JPEG_MAX_SOURCE_PIXELS:
        with raster_source(raw, max_pixels, edge) as result:
            yield result
        return

    w, h = size
    limit = EXTERNAL_MAX if max_pixels >= MODEL_PIXELS else max_pixels
    if w * h > limit or min(w, h) < 8:
        raise PVIError("PIXEL_LIMIT_EXCEEDED", "JPEG source exceeds budget", 422,
                       source_pixels=w*h, limit_pixels=limit, width=w, height=h)
    if not isinstance(raw, DiskRaster):
        with tempfile.TemporaryDirectory(prefix="pvi-jpeg-input-") as tmp:
            snapshot = Path(tmp) / "source"
            snapshot.write_bytes(raw)
            with display_source(DiskRaster(snapshot, len(raw), ""), max_pixels, edge) as result:
                yield result
        return
    with raw.path.open("rb") as stream, JpegImagePlugin.JpegImageFile(stream) as header:
        if header.size != size or header.info.get("progressive") or header.mode not in ("RGB", "L"):
            raise PVIError("IMAGE_DECODE_FAILED", "Invalid baseline JPEG", 422)
        original = size[::-1] if header.getexif().get(274) in (5, 6, 7, 8) else size
        _check_scan(stream, raw.size - stream.tell() - 2)
    binary = shutil.which("magick")
    if not binary:
        raise PVIError("RASTER_DECODER_UNAVAILABLE", "此大图需要 ImageMagick。", 503)
    edge = min(edge, 2560)
    with _raster_slots, tempfile.TemporaryDirectory(prefix="pvi-jpeg-") as folder:
        root = Path(folder)
        (root / "policy.xml").write_text(
            '<policymap><policy domain="delegate" rights="none" pattern="*"/>'
            '<policy domain="filter" rights="none" pattern="*"/></policymap>', encoding="ascii")
        # Limit the decoder itself to the native 1/8 dimensions. Spill large
        # pixel caches to bounded scratch. Only the final fit reaches Pillow.
        side = str((max(size) + 7) // 8)
        args = [binary, "-regard-warnings", "-limit", "thread", "2", "-limit", "memory", "32MiB",
                "-limit", "map", "128MiB", "-limit", "disk", "256MiB", "-limit", "area", "8000000",
                "-limit", "width", side, "-limit", "height", side, "-limit", "list-length", "2",
                "-define", "jpeg:size=1x1", f"JPEG:{raw.path}[0]", "-auto-orient", "-filter", "Lanczos",
                "-resize", f"{edge}x{edge}>", "-colorspace", "sRGB", "-depth", "8", "-strip", "PNG:-"]
        try:
            data = _run_preview(args, _preview_guard.get() or (lambda: None),
                                env={**os.environ, "MAGICK_TEMPORARY_PATH": folder, "MAGICK_CONFIGURE_PATH": folder},
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise PVIError("RASTER_DECODE_TIMEOUT", "JPEG preview timed out", 422) from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise PVIError("IMAGE_DECODE_FAILED", "Bounded JPEG decode failed", 422,
                           reason="JPEG_EXTERNAL_FAILED") from exc
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if max(image.size) > edge or image.width * image.height > min(max_pixels, 8_000_000):
                raise PVIError("PIXEL_LIMIT_EXCEEDED", "Invalid derived dimensions", 422)
            image.load()
            yield image, "JPEG", original
