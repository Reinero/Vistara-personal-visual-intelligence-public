"""Bounded RGB PSD preview proxy for large pixel and group documents.

Use the existing compositor for groups, clipping and blend modes. The proxy
carries reduced pixel data only. PSD channel records are accessed here so the
rest of the application stays independent of the parser's internal format.
"""

import math

PREVIEW_PIXELS = 32 * 1024**2
CANVAS_PIXELS = 1_200_000


def _sampled_channel(channel, width, height, xs, ys):
    import numpy as np
    from psd_tools.compression import rle_impl
    from psd_tools.constants import Compression

    data = channel.data
    output = np.empty((len(ys), len(xs)), dtype=np.uint8)
    if channel.compression == Compression.RAW:
        if len(data) != width * height:
            raise ValueError("Invalid raw PSD channel length")
        return np.frombuffer(data, dtype=np.uint8).reshape(height, width)[np.ix_(ys, xs)]

    if channel.compression != Compression.RLE or len(data) < 2 * height:
        raise ValueError("Unsupported reduced PSD channel")
    counts = np.frombuffer(data, dtype=">u2", count=height)
    ends = np.cumsum(counts, dtype=np.int64) + 2 * height
    if ends[-1] != len(data):
        raise ValueError("Invalid PSD RLE row table")
    for i, y in enumerate(ys):
        start = ends[y - 1] if y else 2 * height
        record = data[start:ends[y]]
        if not record:
            raise ValueError("Empty PSD RLE row")
        line = rle_impl.decode(record, width)
        if len(line) != width:
            raise ValueError("Invalid decoded PSD row")
        output[i] = np.frombuffer(line, dtype=np.uint8)[xs]
    return output


def _rgba(layer, source, target):
    import numpy as np
    from PIL import Image
    from psd_tools.constants import ChannelID

    left, top, right, bottom = source
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0 or not layer.has_pixels():
        return Image.new("RGBA", (1, 1))

    # Sample up to two rows and columns per output pixel, then filter in RGBA
    # so transparent edge colours cannot bleed into the visible preview.
    def coordinates(begin, pixels, output):
        count = min(pixels, 2 * output)
        return begin + (np.arange(count, dtype=np.int64) * 2 + 1) * pixels // (2 * count)

    xs = coordinates(left - layer.left, width, target[0])
    ys = coordinates(top - layer.top, height, target[1])
    ids = (0, 1, 2, ChannelID.TRANSPARENCY_MASK)
    channels = {info.id: channel for info, channel in zip(layer._record.channel_info, layer._channels)}
    sampled = {}
    planes = np.zeros((len(ys), len(xs), 4), dtype=np.uint8)
    for index, channel_id in enumerate(ids):
        channel = channels.get(channel_id)
        if channel is None:
            if index == 3:
                planes[:, :, index] = 255
                continue
            raise ValueError("Missing PSD RGB channel")
        signature = channel.compression, channel.data
        if signature not in sampled:
            sampled[signature] = _sampled_channel(channel, layer.width, layer.height, xs, ys)
        planes[:, :, index] = sampled[signature]
    with Image.fromarray(planes) as image:
        return image.resize(target, Image.Resampling.BOX)


def supports_regions(psd, layers):
    from psd_tools.constants import Compression, Resource, Tag

    if psd.depth != 8 or psd.color_mode.name != "RGB" or not layers:
        return False
    profile = psd.image_resources.get_data(Resource.ICC_PROFILE)
    if profile is not None:
        from io import BytesIO
        from PIL import ImageCms

        if not isinstance(profile, bytes) or len(profile) > 4 * 1024**2:
            return False
        try:
            if ImageCms.getOpenProfile(BytesIO(profile)).profile.xcolor_space.strip() != "RGB":
                return False
        except ImageCms.PyCMSError:
            return False
    for layer in layers.values():
        if (layer.kind not in {"pixel", "group"} or (layer.is_group() and layer.clipping) or layer.has_effects() or layer.has_vector_mask()
                or layer.has_mask() or layer.fill_opacity != 255
                or Tag.KNOCKOUT_SETTING in layer.tagged_blocks
                or Tag.CHANNEL_BLENDING_RESTRICTIONS_SETTING in layer.tagged_blocks):
            return False
        if not layer.is_group():
            if any(ch.compression not in {Compression.RAW, Compression.RLE} for ch in layer._channels):
                return False
    return True


def scaled_document(psd, layers, edge):
    if max(psd.size) <= edge or not supports_regions(psd, layers):
        return None
    areas = area_for(layers, (0, 0, *psd.size))
    scale = min(edge / max(psd.size), math.sqrt(CANVAS_PIXELS / (psd.width * psd.height)),
                math.sqrt(PREVIEW_PIXELS / max(1, areas)))
    size = tuple(max(1, round(side * scale)) for side in psd.size)
    return region_document(psd, layers, (0, 0, *psd.size), size)


def region_document(psd, layers, box, size):
    from psd_tools import PSDImage
    from psd_tools.constants import Compression, Resource, Tag

    ids = {id(layer): key for key, layer in layers.items()}
    x, y, right, bottom = box
    sx, sy = size[0] / (right - x), size[1] / (bottom - y)
    proxy = PSDImage.new("RGBA", size)
    if Resource.ICC_PROFILE in psd.image_resources:
        proxy.image_resources[Resource.ICC_PROFILE] = psd.image_resources[Resource.ICC_PROFILE]
    mapping = {}

    def copy(source, parent):
        for layer in source:
            key = ids[id(layer)]
            if layer.is_group():
                new = parent.create_group(opacity=layer.opacity, blend_mode=layer.blend_mode)
                copy(layer, new)
            else:
                cropped = _intersect(layer.bbox, box)
                left, top, right, bottom = cropped
                x1, x2 = round((left - x)*sx), round((right - x)*sx)
                y1, y2 = round((top - y)*sy), round((bottom - y)*sy)
                # Keep transparent placeholders so clipping chains preserve their bases.
                target = max(1, x2 - x1), max(1, y2 - y1)
                from PIL import Image

                with (_rgba(layer, cropped, target) if x2 > x1 and y2 > y1 else Image.new("RGBA", (1, 1))) as image:
                    new = parent.create_pixel_layer(image, top=max(0, y1), left=max(0, x1), opacity=layer.opacity,
                                                    blend_mode=layer.blend_mode, compression=Compression.RAW)
            new.visible = layer.visible
            if layer.clipping:
                new.clipping = True
            for tag in (Tag.BLEND_CLIPPING_ELEMENTS, Tag.TRANSPARENCY_SHAPES_LAYER, Tag.BLEND_INTERIOR_ELEMENTS):
                if tag in layer.tagged_blocks:
                    new.tagged_blocks[tag] = layer.tagged_blocks[tag]
            mapping[key] = new

    copy(psd, proxy)
    return proxy, mapping


def _intersect(first, second):
    return (max(first[0], second[0]), max(first[1], second[1]),
            min(first[2], second[2]), min(first[3], second[3]))


def area_for(layers, box):
    areas = 0
    for layer in layers.values():
        if not layer.is_group():
            left, top, right, bottom = _intersect(layer.bbox, box)
            areas += max(1, right - left) * max(1, bottom - top) if right > left and bottom > top else 1
    return areas
