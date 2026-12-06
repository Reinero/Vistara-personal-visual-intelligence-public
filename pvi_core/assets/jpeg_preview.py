"""Bounded reduced-size decoding for large, single-scan baseline JPEGs."""

from contextlib import contextmanager
from io import BytesIO
import re

from PIL import Image, JpegImagePlugin

from pvi_core.kernel.types import PVIError

LARGE_JPEG_MAX_SOURCE_PIXELS = 400_000_000
LARGE_JPEG_MAX_DECODED_PIXELS = 8_000_000
JPEG_HEADER_LIMIT = 8 * 1024**2
_SCAN_MARKER = re.compile(b"\xff(?=[^\xff\x00\xd0-\xd7])")


def completed_progressive_scans(raw, start, layers):
    """Keep complete contiguous scans, beginning with DC for every component."""
    count = len(layers)
    header = start - (8 + 2 * count)
    if header < 0 or raw[header:header + 2] != b"\xff\xda" or raw[header + 4] != count:
        return None
    if (set(raw[header + 5:start - 3:2]) != {layer[0] for layer in layers}
            or raw[start - 3:start - 1] != b"\0\0" or raw[start - 1] >> 4):
        return None
    last_complete = None
    for index in range(128):
        marker = _SCAN_MARKER.search(raw, start)
        if marker is None:
            break
        pos = marker.start()
        boundary = pos
        # Progressive encoders can redefine Huffman tables between scans.
        while raw[pos:pos + 2] == b"\xff\xc4":
            table_size = int.from_bytes(raw[pos + 2:pos + 4], "big")
            if table_size < 19:
                break
            pos += 2 + table_size
        if raw[pos:pos + 2] != b"\xff\xda":
            break
        length = int.from_bytes(raw[pos + 2:pos + 4], "big")
        if pos + 2 + length > len(raw) or length < 8 or length != 6 + 2 * raw[pos + 4]:
            break
        if boundary <= start:
            break
        if index:
            last_complete = boundary
        start = pos + 2 + length
    return raw[:last_complete] + b"\xff\xd9" if last_complete is not None else None


def _baseline_size(raw):
    # Only admit an interleaved baseline scan containing every component.
    # Progressive and non-interleaved JPEGs can require full coefficient buffers.
    if not raw.startswith(b"\xff\xd8\xff"):
        return None
    offset = 2
    header_end = min(len(raw), JPEG_HEADER_LIMIT)
    frame = None
    while offset + 3 < header_end and raw[offset] == 0xFF:
        while offset < header_end and raw[offset] == 0xFF:
            offset += 1
        if offset + 2 >= header_end:
            break
        marker = raw[offset]
        length = int.from_bytes(raw[offset + 1 : offset + 3], "big")
        start, end = offset + 3, offset + 1 + length
        if length < 2 or end > header_end:
            break
        if marker == 0xC0:
            if length < 11 or raw[start] != 8:
                break
            components = raw[start + 5]
            if components not in (1, 3) or length != 8 + 3 * components or frame:
                break
            height = int.from_bytes(raw[start + 1 : start + 3], "big")
            width = int.from_bytes(raw[start + 3 : start + 5], "big")
            frame = (width, height, set(raw[start + 6 : end : 3]))
            if len(frame[2]) != components:
                break
        elif marker == 0xDA:
            if not frame or length < 8:
                break
            count = raw[start]
            if (
                length == 6 + 2 * count
                and count == len(frame[2])
                and set(raw[start + 1 : end - 3 : 2]) == frame[2]
                and raw[end - 3 : end] == b"\x00?\x00"
            ):
                return frame[:2]
            break
        elif marker == 0xE2 and raw[start : start + 4] == b"MPF\x00":
            break
        offset = end
    return None


@contextmanager
def open_preview_source(raw, max_pixels, edge, *, stream=None):
    """Yield a Pillow source and optional original EXIF-oriented dimensions."""
    size = _baseline_size(raw)
    full_budget = min(max_pixels, Image.MAX_IMAGE_PIXELS or LARGE_JPEG_MAX_SOURCE_PIXELS)
    if not size or size[0] * size[1] <= full_budget:
        if stream is not None:
            yield None, None
            return
        with Image.open(BytesIO(raw)) as image:
            yield image, None
        return

    width, height = size
    if width * height > LARGE_JPEG_MAX_SOURCE_PIXELS:
        raise PVIError("PIXEL_LIMIT_EXCEEDED", "JPEG exceeds the large-image source limit", 422)
    budget = min(max_pixels, LARGE_JPEG_MAX_DECODED_PIXELS)
    choices = []
    for denominator in (2, 4, 8):
        out = ((width + denominator - 1) // denominator, (height + denominator - 1) // denominator)
        if out[0] * out[1] <= budget:
            choices.append((denominator, out))
    if not choices:
        raise PVIError("PIXEL_LIMIT_EXCEEDED", "JPEG preview cannot fit the decoded pixel limit", 422)
    denominator, output = next(
        (choice for choice in reversed(choices) if max(choice[1]) >= min(edge, max(size))), choices[0]
    )
    # The plugin opens just the validated JPEG and leaves the global Pillow pixel limit intact.
    with JpegImagePlugin.JpegImageFile(stream if stream is not None else BytesIO(raw)) as image:
        original_size = image.size
        if original_size != size:
            raise PVIError("IMAGE_DECODE_FAILED", "JPEG dimensions could not be verified", 422)
        if image.getexif().get(274) in {5, 6, 7, 8}:
            original_size = size[::-1]
        image.draft(image.mode, (max(1, width // denominator), max(1, height // denominator)))
        if image.width > output[0] or image.height > output[1] or image.width * image.height > budget:
            raise PVIError("PIXEL_LIMIT_EXCEEDED", "JPEG decoder could not honor the preview limit", 422)
        yield image, original_size
