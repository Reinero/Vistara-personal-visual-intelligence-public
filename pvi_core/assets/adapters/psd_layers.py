"""Isolated read-only PSD layer decoding, used only by interactive preview."""

import base64
import json
import os
import struct
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryFile

from pvi_core.kernel.types import PVIError

SOURCE_PIXELS = 64_000_000
VIEW_EDGE = 1200
MAX_LAYERS = 1500
MAX_DEPTH = 40
FRAME_BYTES = 9 * 1024**2
MEMORY_BYTES = 1536 * 1024**2


def inspect_document(request):
    from psd_tools import ParseLimitError, ParseLimits, PSDImage

    from pvi_core.assets.adapters.files import LocalImageFiles
    from pvi_core.platform.config import ImagesConfig

    files = LocalImageFiles(Path(request["data"]), ImagesConfig())
    with TemporaryFile(dir=files.data_dir) as snapshot:
        files.stream_source(
            Path(request["path"]), Path(request["root"]), request["limit"],
            expected=request["sha256"], output=snapshot,
        )
        snapshot.seek(0)
        header = snapshot.read(26)
        if len(header) != 26:
            raise PVIError("PSD_PREVIEW_INVALID", "无法读取 PSD 文档头。", 422)
        signature, version, _, height, width, _, _ = struct.unpack(">4sH6xHIIHH", header)
        if signature != b"8BPS" or version != 1 or not 0 < width * height <= SOURCE_PIXELS:
            raise PVIError("PSD_PREVIEW_LIMIT", "此文档超过交互预览支持范围。可继续查看原始合成图。", 422)
        snapshot.seek(0)
        parse_limits = ParseLimits(
            max_read_bytes=request["limit"], max_total_bytes=2 * request["limit"],
            max_objects=350_000, max_nesting_depth=MAX_DEPTH,
        )
        try:
            psd = PSDImage.open(snapshot, parse_limits=parse_limits, max_alloc_bytes=MEMORY_BYTES // 2)
        except ParseLimitError as exc:
            raise PVIError("PSD_PREVIEW_LIMIT", "PSD 图层结构超过交互预览预算。", 422) from exc

    layers = {}
    tree = []

    def walk(group, parent=None, depth=0):
        if depth >= MAX_DEPTH:
            raise PVIError("PSD_PREVIEW_LIMIT", "图层组嵌套过深。可继续查看原始合成图。", 422)
        for layer in reversed(group):
            identity = len(layers)
            if identity >= MAX_LAYERS:
                raise PVIError("PSD_PREVIEW_LIMIT", "图层过多。可继续查看原始合成图。", 422)
            is_group = layer.is_group()
            layers[identity] = layer
            tree.append({"id": identity, "parent": parent, "name": layer.name[:240],
                         "group": is_group, "visible": bool(layer.visible), "kind": layer.kind})
            if is_group:
                walk(layer, identity, depth + 1)

    walk(psd)
    return psd, layers, {"width": psd.width, "height": psd.height, "layers": tree}


def render(psd, layers, request):
    from PIL import Image

    chosen = request.get("solo")
    overrides = {int(key): flag for key, flag in request["visibility"].items()}
    if (chosen is not None and chosen not in layers) or not overrides.keys() <= layers.keys():
        raise PVIError("PSD_LAYER_INVALID", "请求的图层不在此文档中。", 422)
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
    ratio = min(1, VIEW_EDGE / max(width, height))
    dw, dh = max(1, round(width * ratio)), max(1, round(height * ratio))
    # Render large documents in bounded viewports. Only the final reduced canvas survives each tile.
    step = max(1, round(2600 * ratio)) if width * height > 12_000_000 else VIEW_EDGE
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


def main():
    if os.name != "nt":
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES if soft == resource.RLIM_INFINITY
                                                else min(soft, MEMORY_BYTES), hard))
    psd = layers = None
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
            if request["action"] == "open":
                if psd is not None:
                    raise ValueError("session already open")
                psd, layers, reply = inspect_document(request)
            else:
                with render(psd, layers, request) as output:
                    encoded = BytesIO()
                    output.save(encoded, "PNG", compress_level=1)
                    reply = {"png": base64.b64encode(encoded.getbuffer()).decode("ascii")}
            data = json.dumps(reply, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            if len(data) > FRAME_BYTES:
                raise PVIError("PSD_PREVIEW_LIMIT", "预览输出超过大小限制。", 422)
        except PVIError as error:
            data = json.dumps({"error": [error.code, error.message, error.status]}).encode("ascii")
        except ImportError:
            data = json.dumps({"error": ["PSD_PREVIEW_DEPENDENCY", "PSD 图层渲染组件不可用。", 503]}).encode("ascii")
        except MemoryError:
            data = json.dumps({"error": ["PSD_PREVIEW_LIMIT", "PSD 图层预览超过内存预算。", 422]}).encode("ascii")
        except Exception:
            data = json.dumps({"error": ["PSD_PREVIEW_DECODE", "无法渲染此 PSD 图层。可继续查看原始合成图。", 422]}).encode("ascii")
        sys.stdout.buffer.write(data + b"\n")
        sys.stdout.buffer.flush()
