"""Read-only candidate search and explicit save-as of complete RGB PNG rows."""
import argparse
import hashlib
import io
import sqlite3
import struct
import zlib
from contextlib import closing
from pathlib import Path

from PIL import Image

from pvi_core.assets.ingest_diagnostics import diagnose
from pvi_core.platform.file_safety import has_link

MAX_BYTES = 64 * 1024**2
MAX_PIXELS = 12_000_000


def _read(path):
    if has_link(path) or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("文件不可用或超出恢复预算")
    with path.open("rb") as f:
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("恢复文件过大")
    return data


def _chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def partial_png(data):
    # Preserve complete filtered scanlines, never synthesize the missing bottom.
    if len(data) > MAX_BYTES or data[12:16] != b"IHDR" or data[24:29] != b"\x08\x02\0\0\0":
        raise ValueError("仅支持非交错 8 位 RGB PNG")
    w, h = struct.unpack_from(">II", data, 16)
    if not 0 < w*h <= MAX_PIXELS or diagnose(data, "").get("reason") != "PNG_TRUNCATED":
        raise ValueError("不是可恢复的截断 PNG")
    decoder = zlib.decompressobj()
    stride = 1 + 3*w
    rows = bytearray()
    offset = 8
    while offset + 8 <= len(data):
        n, kind = struct.unpack_from(">I4s", data, offset)
        if kind == b"IDAT":
            rows.extend(decoder.decompress(data[offset+8:offset+8+n], stride*h+1-len(rows)))
            if len(rows) > stride*h:
                raise ValueError("像素数据超出声明尺寸")
        elif kind not in (b"IHDR", b"pHYs", b"tEXt", b"iTXt", b"tIME"):
            raise ValueError("未验证的 PNG 附加信息，不自动恢复")
        offset += n+12
    height = len(rows)//stride
    if not height:
        raise ValueError("缺少完整像素行")
    header = struct.pack(">II", w, height) + data[24:29]
    result = (data[:8] + _chunk(b"IHDR", header) + _chunk(b"IDAT", zlib.compress(rows[:height*stride]))
              + _chunk(b"IEND", b""))
    with Image.open(io.BytesIO(result), formats=["PNG"]) as im:
        im.load()
    return result


def candidates(db, path, data):
    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG"]) as im:
        w, h = im.size
        if w*h > MAX_PIXELS:
            raise ValueError("超出恢复像素预算")
        fmt = im.format
    # The synthetic JPEG terminator is for comparison only. Never publish this probe.
    probe = partial_png(data) if fmt == "PNG" else data + b"\xff\xd9"
    with Image.open(io.BytesIO(probe), formats=[fmt]) as im:
        box = (0, 0, w, min(im.height, 500))
        pixels = im.crop(box).convert("RGB").tobytes()
    for name, digest, root in db.execute("""
        SELECT f.normalized_path,a.sha256,l.root FROM assets a JOIN asset_files f USING(asset_id)
        JOIN libraries l USING(library_id) JOIN asset_visibility v USING(asset_id)
        WHERE a.width=? AND a.height=? AND a.format=? AND f.status='AVAILABLE'
          AND a.retired_at IS NULL AND l.enabled=1 AND l.retired_at IS NULL AND v.hidden=0
          AND f.size<=? AND substr(f.normalized_path,-length(?))=? COLLATE NOCASE
        ORDER BY f.normalized_path LIMIT 32""", (w, h, fmt, MAX_BYTES, path.name, path.name)):
        try:
            if not Path(name).resolve().is_relative_to(Path(root).resolve()):
                continue
            raw = _read(Path(name))
            if hashlib.sha256(raw).hexdigest() != digest or (fmt == "JPEG" and not raw.endswith(b"\xff\xd9")):
                continue
            with Image.open(io.BytesIO(raw), formats=[fmt]) as candidate:
                if candidate.size != (w, h):
                    continue
                candidate.load()
                if pixels == candidate.crop(box).convert("RGB").tobytes():
                    yield name, digest
        except (OSError, ValueError, Image.DecompressionBombError):
            continue


def recover(database, path, output=None):
    data = _read(path)
    with closing(sqlite3.connect(database.absolute().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        matches = list(candidates(db, path, data))
        if matches or output is None:
            return matches
        if (not output.name.endswith(".partial.png") or has_link(output)
                or any(output.resolve().is_relative_to(Path(root).resolve())
                       for root, in db.execute("SELECT root FROM libraries"))):
            raise ValueError("请指定图库之外的新文件 *.partial.png")
    result = partial_png(data)
    with output.open("xb") as stream:
        stream.write(result)
    return []


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("file", type=Path)
    parser.add_argument("--save-rows", type=Path)
    args = parser.parse_args()
    found = recover(args.database, args.file, args.save_rows)
    for name, digest in found:
        print("候选副本，需人工确认", name, digest)
    if not found:
        print("未找到同名后缀、同尺寸、顶部像素匹配的已登记副本。", args.save_rows or "")
