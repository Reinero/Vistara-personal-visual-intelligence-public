"""Render an immutable merged preview or a transient layer view."""

import math
from collections import OrderedDict

from pvi_core.assets.adapters.psd_scaled_document import scaled_document, supports_regions
from pvi_core.assets.adapters.psd_viewport import ViewportTiles
from pvi_core.kernel.types import PVIError

VIEW_EDGE = 2048
ORIGINAL_EDGE = 4096
ORIGINAL_PIXELS = 12_000_000


def original(psd):
    from PIL import Image

    if not psd.has_preview():
        raise PVIError("PSD_PREVIEW_NO_COMPOSITE", "PSD 没有内嵌的原始合成图。", 422)
    source = psd.topil()
    if source is None:
        raise PVIError("PSD_PREVIEW_NO_COMPOSITE", "无法读取 PSD 原始合成图。", 422)
    with source:
        result = source.convert("RGBA")
        scale = min(1, ORIGINAL_EDGE / max(result.size), math.sqrt(ORIGINAL_PIXELS / (result.width * result.height)))
        if scale < 1:
            result.thumbnail((max(1, int(result.width * scale)), max(1, int(result.height * scale))),
                             Image.Resampling.LANCZOS)
        return result


class LayerRenderer:
    """Keep only a small set of scaled normal pixel layers per worker session."""

    def __init__(self, psd, layers):
        self.psd = psd
        self.layers = layers
        self.keys = {id(layer): key for key, layer in layers.items()}
        self.cache = OrderedDict()
        self.bytes = 0
        self.proxy = None
        self.proxy_checked = False
        self.viewport = None
        try:
            if supports_regions(psd, layers):
                self.viewport = ViewportTiles(psd, layers)
            self.fast = self._supports_scaled_composite()
        except (OSError, ValueError):
            self.fast = False

    def _supports_scaled_composite(self):
        from psd_tools.constants import BlendMode, Resource, Tag

        if self.psd.depth != 8 or self.psd.color_mode.name != "RGB" or Resource.ICC_PROFILE in self.psd.image_resources:
            return False
        for layer in self.layers.values():
            if (layer.clipping or layer.has_vector_mask() or layer.has_effects()
                    or layer.fill_opacity != 255 or Tag.KNOCKOUT_SETTING in layer.tagged_blocks
                    or Tag.CHANNEL_BLENDING_RESTRICTIONS_SETTING in layer.tagged_blocks):
                return False
            mask = layer.mask
            if mask is not None and not mask.disabled and (
                layer.is_group() or mask.bbox != layer.bbox or mask.parameters or mask.has_real()
            ):
                return False
            if layer.is_group():
                if layer.blend_mode != BlendMode.PASS_THROUGH or layer.opacity != 255:
                    return False
            elif layer.kind != "pixel" or layer.blend_mode != BlendMode.NORMAL or layer.bbox[0] < 0 or layer.bbox[1] < 0:
                return False
        return True

    def _tile(self, key, layer, scale):
        from PIL import Image, ImageChops

        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        source = layer.topil()
        if source is None:
            return None
        left, top, right, bottom = layer.bbox
        x, y = round(left * scale), round(top * scale)
        size = max(1, round(right * scale) - x), max(1, round(bottom * scale) - y)
        if size[0] * size[1] > VIEW_EDGE**2:
            raise ValueError("Oversized PSD region")
        with source:
            with source.convert("RGBA") as rgba:
                if layer.mask is not None and not layer.mask.disabled:
                    mask = layer.mask.topil(real=False)
                    if mask is not None:
                        with mask, mask.convert("L") as coverage, rgba.getchannel("A") as alpha:
                            with ImageChops.multiply(alpha, coverage) as combined:
                                rgba.putalpha(combined)
                tile = rgba.resize(size, Image.Resampling.LANCZOS)
        while self.cache and (len(self.cache) >= 12 or self.bytes + tile.width * tile.height * 4 > 96 * 1024**2):
            _, (old, _) = self.cache.popitem(last=False)
            self.bytes -= old.width * old.height * 4
            old.close()
        self.bytes += tile.width * tile.height * 4
        self.cache[key] = tile, (x, y)
        return self.cache[key]

    def _scaled(self, overrides, opacity):
        from PIL import Image

        scale = min(1, VIEW_EDGE / max(self.psd.size))
        canvas = Image.new("RGBA", tuple(max(1, round(side * scale)) for side in self.psd.size))

        def draw(group):
            for layer in group:
                key = self.keys[id(layer)]
                if not overrides.get(key, layer.visible):
                    continue
                if layer.is_group():
                    draw(layer)
                    continue
                item = self._tile(key, layer, scale)
                if item is None:
                    continue
                tile, pos = item
                strength = opacity.get(key, layer.opacity * 100 / 255) / 100
                if strength >= 1:
                    canvas.alpha_composite(tile, pos)
                elif strength > 0:
                    with tile.copy() as faded, tile.getchannel("A") as alpha:
                        faded.putalpha(alpha.point(lambda value: round(value * strength)))
                        canvas.alpha_composite(faded, pos)
        try:
            draw(self.psd)
        except BaseException:
            canvas.close()
            raise
        return canvas

    def render(self, request):
        chosen = request.get("solo")
        if request.get("viewport") is not None:
            if self.viewport is None or chosen is not None:
                raise PVIError("PSD_VIEWPORT_UNSUPPORTED", "此图层组合暂不支持分区重算。", 422)
            changes = {int(key) for key in request["visibility"]} | {int(key) for key in request.get("opacity", {})}
            if not changes <= self.layers.keys():
                raise PVIError("PSD_LAYER_INVALID", "请求的图层不在此文档中。", 422)
            return self.viewport.render(request["viewport"],
                                        lambda psd, layers: composite(psd, layers, request, native=True), changes)
        # Preserve the detailed crop for ordinary single-layer previews. A large
        # crop uses the same bounded document as the composite.
        selected = self.layers.get(chosen)
        uses_proxy = chosen is None or (selected is not None and selected.width * selected.height > 12_000_000)
        if not self.fast and not self.proxy_checked and uses_proxy:
            self.proxy_checked = True
            try:
                self.proxy = scaled_document(self.psd, self.layers, VIEW_EDGE)
            except (OSError, ValueError):
                pass
        if self.proxy is not None and uses_proxy:
            return composite(*self.proxy, request)
        return composite(self.psd, self.layers, request, fast=self._scaled if self.fast else None)


def composite(psd, layers, request, *, fast=None, native=False):
    chosen = request.get("solo")
    overrides = {int(key): flag for key, flag in request["visibility"].items()}
    opacity = {int(key): value for key, value in request.get('opacity', {}).items()}
    if (chosen is not None and chosen not in layers) or not (overrides.keys() | opacity.keys()) <= layers.keys():
        raise PVIError("PSD_LAYER_INVALID", "请求的图层不在此文档中。", 422)
    if fast is not None and chosen is None and not any(layers[key].is_group() for key in opacity):
        try:
            return fast(overrides, opacity)
        except ValueError:
            pass
    previous = {key: layers[key].opacity for key in opacity}
    try:
        for key, value in opacity.items():
            layers[key].opacity = round(value * 255 / 100)
        return _draw(psd, layers, chosen, overrides, native=native)
    finally:
        for key, value in previous.items():
            layers[key].opacity = value


def _draw(psd, layers, chosen, overrides, *, native=False):
    from PIL import Image

    if chosen is None:
        visible = {id(layers[key]): flag for key, flag in overrides.items()}
        box = psd.viewbox

        def composite(viewport):
            return psd.composite(
                viewport=viewport, ignore_preview=True,
                layer_filter=lambda layer: visible.get(id(layer), layer.visible),
            )
    else:
        selected = layers[chosen]
        left, top, right, bottom = selected.bbox
        box = (max(0, left), max(0, top), min(psd.width, right), min(psd.height, bottom))

        def composite(viewport):
            return selected.composite(viewport=viewport, layer_filter=lambda layer: layer is selected or layer.visible)

    left, top, right, bottom = box
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return Image.new("RGBA", (1, 1))
    ratio = 1 if native else min(1, VIEW_EDGE / max(width, height))
    dw, dh = max(1, round(width * ratio)), max(1, round(height * ratio))
    # Render large documents in bounded viewports. Only the final reduced canvas survives each tile.
    step = max(width, height) if native else (
        max(1, round(1850 * ratio)) if width * height > 12_000_000 else VIEW_EDGE
    )
    canvas = Image.new("RGBA", (dw, dh))
    for y in range(0, dh, step):
        y1 = min(dh, y + step)
        for x in range(0, dw, step):
            x1 = min(dw, x + step)
            viewport = (left + x * width // dw, top + y * height // dh,
                        left + x1 * width // dw, top + y1 * height // dh)
            tile = composite(viewport)
            if tile is not None:
                with tile:
                    with tile.convert("RGBA").resize((x1 - x, y1 - y), Image.Resampling.LANCZOS) as rgba:
                        canvas.paste(rgba, (x, y))
    return canvas
