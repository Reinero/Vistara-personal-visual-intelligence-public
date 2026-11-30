"""Isolated read-only PSD layer decoding, used only by interactive preview."""

import base64
import json
import os
import struct
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryFile

from pvi_core.assets.adapters.psd_render import LayerRenderer, original
from pvi_core.assets.adapters.psd_viewport import original_region, supports_original
from pvi_core.kernel.types import PVIError

SOURCE_PIXELS = 64_000_000
MAX_LAYERS = 1500
MAX_DEPTH = 40
FRAME_BYTES = 48 * 1024**2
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
                         "group": is_group, "visible": bool(layer.visible), "kind": layer.kind,
                         "opacity": round(layer.opacity * 100 / 255),
                         "blend": layer.blend_mode.name.lower()})
            if is_group:
                walk(layer, identity, depth + 1)

    walk(psd)
    return psd, layers, {"width": psd.width, "height": psd.height, "layers": tree,
                         "depth": psd.depth, "color_mode": psd.color_mode.name}


def main():
    if os.name != "nt":
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES if soft == resource.RLIM_INFINITY
                                                else min(soft, MEMORY_BYTES), hard))
    psd = renderer = None
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
            if request["action"] == "open":
                if psd is not None:
                    raise ValueError("session already open")
                psd, layers, reply = inspect_document(request)
                renderer = LayerRenderer(psd, layers)
                reply.update(viewport_layers=renderer.viewport is not None, viewport_original=supports_original(psd))
            else:
                is_original = request["action"] == "original"
                if is_original and request.get("viewport") is not None:
                    image = original_region(psd, request["viewport"])
                else:
                    image = original(psd) if is_original else renderer.render(request)
                with image as output:
                    encoded = BytesIO()
                    if is_original:
                        output.save(encoded, "WEBP", lossless=True, method=0, exact=True)
                    else:
                        output.save(encoded, "PNG", compress_level=1)
                    reply = {"image": base64.b64encode(encoded.getbuffer()).decode("ascii")}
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
