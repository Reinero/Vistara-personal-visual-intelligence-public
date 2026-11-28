"""Read-only decode, thumbnail encode and cached-file read benchmark."""

import argparse
import ctypes
import hashlib
import io
import json
import platform
import random
import sys
import time
from pathlib import Path

import psutil
from PIL import Image, ImageOps
from PIL import __version__ as pillow_version

from scripts.capacity_reference_bench import quantiles


def read_unbuffered(path):
    from ctypes import wintypes

    win = ctypes.WinDLL("kernel32", use_last_error=True)
    win.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    win.CreateFileW.restype = wintypes.HANDLE
    win.VirtualAlloc.argtypes = [wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
    win.VirtualAlloc.restype = wintypes.LPVOID
    win.VirtualFree.argtypes = [wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD]
    win.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    win.CloseHandle.argtypes = [wintypes.HANDLE]
    chunk = 1024**2
    length = path.stat().st_size
    # GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, FILE_FLAG_NO_BUFFERING.
    handle = win.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x20000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = None
    try:
        buffer = win.VirtualAlloc(None, chunk, 0x3000, 4)  # Commit and reserve a page-aligned read buffer.
        if not buffer:
            raise ctypes.WinError(ctypes.get_last_error())
        content = bytearray()
        while len(content) < length:
            read = wintypes.DWORD()
            if not win.ReadFile(handle, buffer, chunk, ctypes.byref(read), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if not read.value:
                raise ValueError("The input size changed during the unbuffered read")
            content.extend(ctypes.string_at(buffer, read.value))
        if len(content) != length:
            raise ValueError("Unbuffered read does not match the original length")
        return bytes(content)
    finally:
        if buffer:
            win.VirtualFree(buffer, 0, 0x8000)
        win.CloseHandle(handle)


def measure(source, output, sample_count, repeats, seed, unbuffered=False):
    source, output = source.resolve(strict=True), output.resolve()
    if output.is_relative_to(source):
        raise ValueError("Use a fresh output directory outside the source tree")
    output.mkdir(parents=True, exist_ok=False)
    # Reservoir sampling bounds manifest memory for large folder collections.
    rng = random.Random(seed)
    chosen = []
    eligible = 0
    formats = {".jpg", ".jpeg", ".png", ".webp"}
    for file in source.rglob("*"):
        if file.suffix.lower() not in formats or not file.is_file():
            continue
        eligible += 1
        if len(chosen) < sample_count:
            chosen.append(file)
        else:
            index = rng.randrange(eligible)
            if index < sample_count:
                chosen[index] = file
    if not chosen:
        raise ValueError("No supported image files")
    proc = psutil.Process()
    cpu0 = proc.cpu_times()
    times = {"source_read": [], "decode_resize": [], "encode_write": [], "cache_read": []}
    manifest, cache = [], []
    rss = proc.memory_info().rss
    for i, file in enumerate(chosen):
        start = time.perf_counter()
        raw = read_unbuffered(file) if unbuffered else file.read_bytes()
        after_read = time.perf_counter()
        with Image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((512, 512), Image.Resampling.LANCZOS)
            after_decode = time.perf_counter()
            dest = output / f"{i}.jpg"
            img.save(dest, "JPEG", quality=85)
        end = time.perf_counter()
        times["source_read"].append((after_read - start) * 1000)
        times["decode_resize"].append((after_decode - after_read) * 1000)
        times["encode_write"].append((end - after_decode) * 1000)
        cache.append(dest)
        manifest.append([hashlib.sha256(raw).hexdigest(), width, height, len(raw), dest.stat().st_size])
        rss = max(rss, proc.memory_info().rss)
    for i in range(repeats):
        file = rng.choice(cache)
        start = time.perf_counter()
        file.read_bytes()
        times["cache_read"].append((time.perf_counter() - start) * 1000)
    if unbuffered and any(hashlib.sha256(file.read_bytes()).hexdigest() != row[0]
                          for file, row in zip(chosen, manifest, strict=True)):
        raise ValueError("Unbuffered and buffered source reads disagree")
    cpu1 = proc.cpu_times()
    report = dict(
        os=platform.platform(),
        python=sys.version,
        pillow=pillow_version,
        seed=seed,
        eligible=eligible,
        selected=len(chosen),
        samples=manifest,
        raw_ms=times,
        percentile_ms={k: quantiles(v) for k, v in times.items()},
        cpu_seconds=cpu1.user + cpu1.system - cpu0.user - cpu0.system,
        observed_rss_bytes=rss,
        cache_bytes=sum(f.stat().st_size for f in cache),
        gpu="CPU-only codec; GPU allocation N/A",
        read_mode=("Win32 FILE_FLAG_NO_BUFFERING; device cache not controlled" if unbuffered
                   else "first pass; OS cache not evicted"),
    )
    (output / "result.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--samples", type=int, default=128)
    parser.add_argument("--reads", type=int, default=200)
    parser.add_argument("--seed", type=int, default=20261126)
    parser.add_argument("--unbuffered", action="store_true", help="Use aligned Win32 reads outside the file cache")
    args = parser.parse_args()
    if args.samples < 1 or args.reads < 1:
        parser.error("positive counts required")
    if args.unbuffered and sys.platform != "win32":
        parser.error("Unbuffered source reads are available on Windows")
    print(measure(args.source, args.output, args.samples, args.reads, args.seed, args.unbuffered)["percentile_ms"])
