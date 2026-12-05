"""Read the embedded RGB composite without visiting PSD layer records."""

from array import array
from contextlib import ExitStack
from io import BytesIO
from math import sqrt

from PIL import Image, ImageCms

MAX_SOURCE_PIXELS = 64_000_000


def read_rgb_composite(stream, edge, max_pixels):
    from psd_tools.compression import rle_impl
    from psd_tools.constants import ColorMode, Compression, Resource
    from psd_tools.psd.header import FileHeader
    from psd_tools.psd.image_resources import ImageResources

    end = stream.seek(0, 2)
    stream.seek(0)
    header = FileHeader.read(stream)
    width, height = header.width, header.height
    if (header.version != 1 or header.depth != 8 or header.channels != 3
            or header.color_mode != ColorMode.RGB or not 0 < width * height <= MAX_SOURCE_PIXELS):
        return None

    def integer(count):
        data = stream.read(count)
        if len(data) != count:
            raise ValueError("Truncated PSD field")
        return int.from_bytes(data, "big")

    def skip_block():
        count = integer(4)
        if stream.tell() + count > end:
            raise ValueError("Truncated PSD section")
        stream.seek(count, 1)

    skip_block()  # Colour mode data.
    marker = stream.tell()
    resources = integer(4)
    if resources > 8 * 1024**2 or stream.tell() + resources > end:
        return None
    stream.seek(marker)
    metadata = ImageResources.read(stream)
    profile = metadata.get_data(Resource.ICC_PROFILE)
    if profile is not None:
        # The external reader also applies orientation. Preserve that behaviour
        # for documents with orientation metadata, and only tag pixels with a valid RGB profile.
        if (not isinstance(profile, bytes) or len(profile) > 4 * 1024**2
                or any(key in metadata for key in (Resource.EXIF_DATA_1, Resource.EXIF_DATA_3,
                                                   Resource.XMP_METADATA))):
            return None
        try:
            if ImageCms.getOpenProfile(BytesIO(profile)).profile.xcolor_space.strip() != "RGB":
                return None
        except (ImageCms.PyCMSError, TypeError):
            return None
    skip_block()  # Layer and mask data is intentionally not parsed.
    compression = integer(2)
    if compression not in {Compression.RAW, Compression.RLE}:
        return None
    counts = array("H")
    if compression == Compression.RLE:
        counts.frombytes(stream.read(height * 3 * 2))
        if len(counts) != height * 3:
            raise ValueError("Truncated PSD scanline table")
        import sys

        if sys.byteorder != "big":
            counts.byteswap()
    required = sum(counts) if counts else width * height * 3
    if required > end - stream.tell():
        raise ValueError("Truncated PSD embedded composite")
    scale = min(1, edge / max(width, height), sqrt(max_pixels / (width * height)))
    target = max(1, int(width * scale)), max(1, int(height * scale))

    with ExitStack() as layers:
        planes = []
        for channel in range(3):
            if counts:
                plane = bytearray(width * height)
                for y in range(height):
                    row = rle_impl.decode(stream.read(counts[channel * height + y]), width)
                    if len(row) != width:
                        raise ValueError("Invalid PSD scanline")
                    plane[y * width : (y + 1) * width] = row
            else:
                plane = stream.read(width * height)
            with Image.frombuffer("L", (width, height), plane, "raw", "L", 0, 1) as native:
                resized = native.resize(target, Image.Resampling.LANCZOS) if target != native.size else native.copy()
            planes.append(layers.enter_context(resized))
        composite = Image.merge("RGB", planes)
        if profile is not None:
            composite.info["icc_profile"] = profile
        return composite
