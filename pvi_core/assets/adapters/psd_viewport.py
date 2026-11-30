"""Small, revision-independent PSD viewport tiles. No rendered pixels reach disk."""

from collections import OrderedDict
from gc import collect
from math import ceil, floor

from pvi_core.assets.adapters.psd_scaled_document import area_for, region_document
from pvi_core.kernel.types import PVIError

MAX_VIEW_PIXELS = 9_000_000
TILE_PIXELS = 1_600_000
TILE_BYTES = 48 * 1024**2
CACHE_BYTES = 192 * 1024**2


def read_bounds(psd, region):
    left, top, right, bottom = box = tuple(region["box"])
    width, height = size = tuple(region["size"])
    if not (0 <= left < right <= psd.width and 0 <= top < bottom <= psd.height
            and 0 < width <= right - left and 0 < height <= bottom - top
            and width * height <= MAX_VIEW_PIXELS):
        raise PVIError("PSD_VIEWPORT_INVALID", "预览视野超出图像或像素预算。", 422)
    return box, size


def supports_original(psd):
    from psd_tools.constants import Compression, Resource

    return (psd.depth == 8 and psd.channels == 3 and psd.color_mode.name == "RGB"
            and Resource.ICC_PROFILE not in psd.image_resources and psd.has_preview()
            and psd._record.image_data.compression in {Compression.RAW, Compression.RLE})


def original_region(psd, region):
    import numpy as np
    from PIL import Image

    from pvi_core.assets.adapters.psd_scaled_document import _sampled_channel

    if not supports_original(psd):
        raise PVIError("PSD_VIEWPORT_UNSUPPORTED", "此 PSD 的原始合成暂不支持分区读取。", 422)
    (left, top, right, bottom), (width, height) = read_bounds(psd, region)
    nx, ny = min(right-left, 2*width), min(bottom-top, 2*height)
    xs = left + (2*np.arange(nx) + 1) * (right-left) // (2*nx)
    ys = top + (2*np.arange(ny) + 1) * (bottom-top) // (2*ny)
    merged = psd._record.image_data
    planes = [_sampled_channel(merged, psd.width, 3*psd.height, xs, ys + i*psd.height) for i in range(3)]
    result = Image.fromarray(np.stack(planes, axis=2))
    if result.size == (width, height):
        return result
    with result:
        return result.resize((width, height), Image.Resampling.LANCZOS)


class ViewportTiles:
    def __init__(self, psd, layers):
        self.psd, self.layers = psd, layers
        self.cache = OrderedDict()
        self.bytes = 0
        self.backdrop = None
        self.has_original = supports_original(psd)

    def _proxy(self, box, size, estimate):
        key = box, size
        if key not in self.cache:
            evicted = False
            while self.cache and (self.bytes + estimate > CACHE_BYTES or len(self.cache) >= 16):
                _, (evicted_proxy, old) = self.cache.popitem(last=False)
                self.bytes -= old
                del evicted_proxy
                evicted = True
            if evicted:
                # Groups and their document have back-references; release evicted pixels promptly.
                collect()
            self.cache[key] = region_document(self.psd, self.layers, box, size), estimate
            self.bytes += estimate
        self.cache.move_to_end(key)
        return self.cache[key][0]

    def _paint_tile(self, canvas, draw, box, size, position):
        left, top, right, bottom = box
        width, height = size
        x, y = position
        estimate = max(len(self.layers) * 4, int(
            4 * area_for(self.layers, box) * width * height / ((right-left) * (bottom-top))
        ))
        if estimate > TILE_BYTES:
            # RLE decodes a whole source scanline. Prefer bands so truncating
            # the same layer horizontally does not decode its rows again.
            if height > 1:
                first = height // 2
                mid = top + round(first * (bottom-top) / height)
                self._paint_tile(canvas, draw, (left, top, right, mid), (width, first), (x, y))
                self._paint_tile(canvas, draw, (left, mid, right, bottom), (width, height-first), (x, y+first))
                return
            if width > 1:
                first = width // 2
                mid = left + round(first * (right-left) / width)
                self._paint_tile(canvas, draw, (left, top, mid, bottom), (first, height), (x, y))
                self._paint_tile(canvas, draw, (mid, top, right, bottom), (width-first, height), (x+first, y))
                return
        with draw(*self._proxy(box, size, estimate)) as image:
            canvas.paste(image, position)

    def _dirty_pixels(self, box, size, changes):
        """Only independent pixel layers are eligible to leave the rest of the stored image intact."""
        if not changes or not self.has_original:
            return None
        bounds = []
        for key in changes:
            layer = self.layers[key]
            if layer.is_group() or layer.clipping:
                return None
            parent = layer.parent
            index = parent.index(layer)
            if index + 1 < len(parent) and parent[index + 1].clipping:
                return None
            bounds.append(layer.bbox)
        left, top, right, bottom = box
        width, height = size
        sx, sy = width/(right-left), height/(bottom-top)
        dirty = (
            max(0, floor((min(b[0] for b in bounds)-left)*sx)-2),
            max(0, floor((min(b[1] for b in bounds)-top)*sy)-2),
            min(width, ceil((max(b[2] for b in bounds)-left)*sx)+2),
            min(height, ceil((max(b[3] for b in bounds)-top)*sy)+2),
        )
        if max(0, dirty[2]-dirty[0]) * max(0, dirty[3]-dirty[1]) >= .75 * width * height:
            return None
        return dirty

    def _backdrop(self, region, box, size):
        key = box, size
        if self.backdrop is None or self.backdrop[0] != key:
            if self.backdrop is not None:
                self.backdrop[1].close()
                self.backdrop = None
            with original_region(self.psd, region) as original:
                self.backdrop = key, original.convert("RGBA")
        return self.backdrop[1].copy()

    def render(self, region, draw, changes):
        from PIL import Image

        box, size = read_bounds(self.psd, region)
        left, top, right, bottom = box
        width, height = size
        dirty = self._dirty_pixels(box, size, changes)
        canvas = Image.new("RGBA", size) if dirty is None else self._backdrop(region, box, size)
        x0, y0, x1, end = (0, 0, width, height) if dirty is None else dirty
        if x1 <= x0 or end <= y0:
            return canvas
        try:
            band = max(1, TILE_PIXELS // (x1-x0))
            for y in range(y0, end, band):
                y1 = min(end, y + band)
                tile = (left + round(x0*(right-left)/width), top + round(y*(bottom-top)/height),
                        left + round(x1*(right-left)/width), top + round(y1*(bottom-top)/height))
                self._paint_tile(canvas, draw, tile, (x1-x0, y1-y), (x0,y))
        except BaseException:
            canvas.close()
            raise
        return canvas
