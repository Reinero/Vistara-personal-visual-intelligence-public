"""Bounded failure classification. Never store exception text or original bytes."""
import struct
import zlib

from pvi_core.assets.jpeg_preview import _baseline_size
from pvi_core.assets.raster import DiskRaster


def diagnose(data, code, cause=None):
    if isinstance(data, DiskRaster):
        return {}
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        start = 8
        view = memoryview(data)
        for _ in range(16384):
            if start + 8 > len(data):
                return {"reason": "PNG_TRUNCATED"}
            n, kind = struct.unpack_from(">I4s", data, start)
            end = start + 8 + n
            if end + 4 > len(data):
                return {"reason": "PNG_TRUNCATED", "expected_bytes": n,
                        "available_bytes": max(0, len(data)-start-8)}
            if zlib.crc32(view[start+4:end]) != struct.unpack_from(">I", data, end)[0]:
                return {"reason": "PNG_CRC"}
            if kind == b"IEND":
                break
            start = end + 4
    if data.startswith(b"\xff\xd8"):
        if code == "PIXEL_LIMIT_EXCEEDED" and (size := _baseline_size(data)):
            return {"width": size[0], "height": size[1], "source_pixels": size[0]*size[1]}
        if "truncated" in str(cause).lower() and not data.endswith(b"\xff\xd9"):
            return {"reason": "JPEG_TRUNCATED"}
    return {}


MESSAGES = {
    "PNG_TRUNCATED": "PNG 数据块不完整。请找回完整文件后重试，不能只补结束标记。",
    "PNG_CRC": "PNG 数据块校验失败。请从可靠副本恢复。",
    "JPEG_TRUNCATED": "JPEG 压缩数据未读完，文件末尾缺失。请寻找完整副本后重试。",
    "JPEG_MULTISCAN": "超大 JPEG 包含额外标记，无法使用受限单扫描解码。",
    "JPEG_EXTERNAL_FAILED": "受限 JPEG 解码未通过。请检查文件完整性和 ImageMagick 支持。",
}


def failure_message(item, fallback):
    if item["code"] == "PIXEL_LIMIT_EXCEEDED" and item.get("source_pixels"):
        size = f"{item['width']} × {item['height']}，" if item.get("width") and item.get("height") else ""
        limit = f"当前上限 {item['limit_pixels']:,} 像素。" if item.get("limit_pixels") else "超出解码预算。"
        return f"{size}{item['source_pixels']:,} 像素。{limit}请另存缩小副本后再导入。"
    return MESSAGES.get(item.get("reason"), fallback)
