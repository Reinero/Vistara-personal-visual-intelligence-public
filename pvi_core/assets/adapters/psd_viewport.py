"""Small, revision-independent PSD viewport tiles. No rendered pixels reach disk."""

from collections import OrderedDict
from gc import collect

from pvi_core.assets.adapters.psd_scaled_document import area_for, region_document
from pvi_core.kernel.types import PVIError

MAX_VIEW_PIXELS = 9_000_000
TILE_EDGE = 1024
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
    xs = left + (2*np.arange(width) + 1) * (right-left) // (2*width)
    ys = top + (2*np.arange(height) + 1) * (bottom-top) // (2*height)
    merged = psd._record.image_data
    planes = [_sampled_channel(merged, psd.width, 3*psd.height, xs, ys + i*psd.height) for i in range(3)]
    return Image.fromarray(np.stack(planes, axis=2))


class ViewportTiles:
    def __init__(self, psd, layers):
        self.psd, self.layers = psd, layers
        self.cache = OrderedDict()
        self.bytes = 0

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
            if width >= height and width > 1:
                first = width // 2
                mid = left + round(first * (right-left) / width)
                self._paint_tile(canvas, draw, (left, top, mid, bottom), (first, height), (x, y))
                self._paint_tile(canvas, draw, (mid, top, right, bottom), (width-first, height), (x+first, y))
                return
            if height > 1:
                first = height // 2
                mid = top + round(first * (bottom-top) / height)
                self._paint_tile(canvas, draw, (left, top, right, mid), (width, first), (x, y))
                self._paint_tile(canvas, draw, (left, mid, right, bottom), (width, height-first), (x, y+first))
                return
        with draw(*self._proxy(box, size, estimate)) as image:
            canvas.paste(image, position)

    def render(self, region, draw):
        from PIL import Image

        (left, top, right, bottom), (width, height) = read_bounds(self.psd, region)
        canvas = Image.new("RGBA", (width, height))
        try:
            for y in range(0, height, TILE_EDGE):
                y1 = min(height, y + TILE_EDGE)
                for x in range(0, width, TILE_EDGE):
                    x1 = min(width, x + TILE_EDGE)
                    box = (left + round(x*(right-left)/width), top + round(y*(bottom-top)/height),
                           left + round(x1*(right-left)/width), top + round(y1*(bottom-top)/height))
                    self._paint_tile(canvas, draw, box, (x1-x, y1-y), (x,y))
        except BaseException:
            canvas.close()
            raise
        return canvas
