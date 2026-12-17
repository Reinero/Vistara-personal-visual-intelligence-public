"""Versioned, disposable display renditions. No model preprocessing or source writes."""

import hashlib
import io
import json
import os
import stat
import re
import time
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore

from filelock import FileLock, Timeout
from PIL import Image, ImageCms, ImageOps, __version__, features

from pvi_core.assets.adapters.files import has_link
from pvi_core.assets.adapters.scope_files import directory_guard
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.rendition_jobs import FAST_FIT_CODEC, LEGACY_CODEC, compatible_recipe
from pvi_core.kernel.types import PVIError, uid

RECIPES = {"fit1600": 1600, "fit2560": 2560}
_CACHE_KEY = re.compile(r"[0-9a-f]{64}")
_slots = BoundedSemaphore(1)


def recipe(name):
    require(name in RECIPES, "RENDITION_RECIPE_INVALID", status=422)
    return {
        "version": "display-rendition-v1",
        "name": name,
        "edge": RECIPES[name],
        "orientation": "TRANSPOSE",
        "color": "ICC_TO_SRGB_OR_ASSUME_SRGB",
        "alpha": "PRESERVE",
        "resize": "LANCZOS_NO_UPSCALE",
        "codec": FAST_FIT_CODEC if name == "fit1600" else LEGACY_CODEC,
        "pillow": __version__,
        "webp": features.version("webp") if features.check("webp") else None,
        "jpeg": features.version("jpg"),
        "zlib": features.version("zlib"),
        "lcms": features.version("littlecms2"),
    }


class RenditionFiles:
    def __init__(self, data_dir, limits, cache_bytes=8 * 1024**3):
        self.root = Path(data_dir) / "renditions-cache"
        self.limits = limits
        self.cache_bytes = cache_bytes
        self.allocation_unit = self._allocation_unit(Path(data_dir))

    @staticmethod
    def _allocation_unit(path):
        path = path.resolve()
        if os.name != "nt":
            existing = next(candidate for candidate in (path, *path.parents) if candidate.is_dir())
            return os.statvfs(existing).f_frsize
        import ctypes
        from ctypes import wintypes

        sectors, sector_bytes = wintypes.DWORD(), wintypes.DWORD()
        ok = ctypes.windll.kernel32.GetDiskFreeSpaceW(
            path.anchor, ctypes.byref(sectors), ctypes.byref(sector_bytes), None, None,
        )
        return sectors.value * sector_bytes.value if ok else 4096

    def cache_charge(self, size):
        unit = self.allocation_unit
        return (size + unit - 1) // unit * unit

    def key(self, sha, name, *, frozen=None):
        require(
            isinstance(sha, str) and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha),
            "RENDITION_IDENTITY_INVALID",
        )
        return checksum({"asset_sha256": sha, "recipe": frozen or recipe(name)})

    def needs_repair(self, sha, name):
        # An absent manifest can mean an intentional eviction or a never-viewed asset.
        meta = self.metadata(sha, name)
        return meta["state"] != "READY" and (self.root / (meta["recipe_key"] + ".json")).is_file()

    def metadata(self, sha, name, *, frozen=None):
        expected = (frozen or recipe(name)).copy()
        key = self.key(sha, name, frozen=expected)
        missing = {"recipe_id": name, "recipe_key": key, "state": "MISSING"}
        if not self.root.exists():
            return missing
        try:
            with directory_guard(self.root):
                manifest = self.root / (key + ".json")
                require(not has_link(manifest), "RENDITION_CORRUPT")
                if not manifest.exists():
                    if frozen is not None or name != "fit1600":
                        return missing
                    expected["codec"] = LEGACY_CODEC
                    key = checksum({"asset_sha256": sha, "recipe": expected})
                    manifest = self.root / (key + ".json")
                    require(not has_link(manifest), "RENDITION_CORRUPT")
                    if not manifest.is_file():
                        return missing
                    missing["recipe_key"] = key
                require(manifest.stat().st_size <= 16384, "RENDITION_CORRUPT")
                envelope = json.loads(manifest.read_text(encoding="utf-8"))
                data = envelope["data"]
                require(
                    checksum(data) == envelope["checksum"]
                    and data["asset_sha256"] == sha
                    and data["recipe"] == expected
                    and data["recipe_key"] == key,
                    "RENDITION_CORRUPT",
                )
                require(
                    set(data)
                    == {
                        "asset_sha256",
                        "recipe",
                        "recipe_key",
                        "content_hash",
                        "width",
                        "height",
                        "format",
                        "byte_size",
                        "file",
                    },
                    "RENDITION_CORRUPT",
                )
                digest = data["content_hash"]
                require(
                    isinstance(digest, str)
                    and len(digest) == 64
                    and all(c in "0123456789abcdef" for c in digest),
                    "RENDITION_CORRUPT",
                )
                require(
                    data["format"] in {"PNG", "JPEG", "WEBP"} and data["file"] == f"{key}-{digest}.bin",
                    "RENDITION_CORRUPT",
                )
                require(
                    all(type(data[k]) is int and 0 < data[k] <= RECIPES[name] for k in ("width", "height"))
                    and type(data["byte_size"]) is int
                    and 0 < data["byte_size"] <= 32 * 1024**2,
                    "RENDITION_CORRUPT",
                )
                content = self.root / data["file"]
                require(not has_link(content), "RENDITION_CORRUPT")
                if not content.is_file():
                    return missing
                return {
                    "recipe_id": name,
                    "recipe_key": key,
                    "state": "READY",
                    **{k: data[k] for k in ("content_hash", "width", "height", "format", "byte_size")},
                }
        except (OSError, ValueError, KeyError, TypeError, PVIError):
            return missing | {"state": "BROKEN", "reason_code": "RENDITION_CORRUPT"}

    def read(self, sha, name, *, frozen=None):
        meta = self.metadata(sha, name, frozen=frozen)
        require(meta["state"] == "READY", "RENDITION_NOT_READY", "屏幕预览尚未准备", 409)
        path = self.root / f"{meta['recipe_key']}-{meta['content_hash']}.bin"
        with directory_guard(self.root):
            require(not has_link(path), "RENDITION_CORRUPT")
            try:
                with path.open("rb") as stream:
                    raw = stream.read(32 * 1024**2 + 1)
            except FileNotFoundError as exc:
                raise PVIError("RENDITION_NOT_READY", "屏幕预览尚未准备", 409) from exc
        require(
            len(raw) == meta["byte_size"] and hashlib.sha256(raw).hexdigest() == meta["content_hash"],
            "RENDITION_CORRUPT",
        )
        try:
            with Image.open(io.BytesIO(raw)) as image:
                require(
                    image.size == (meta["width"], meta["height"])
                    and image.format == meta["format"]
                    and getattr(image, "n_frames", 1) == 1,
                    "RENDITION_CORRUPT",
                )
                image.verify()
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise PVIError("RENDITION_CORRUPT", "派生预览文件损坏，请重新准备", 409) from exc
        manifest = self.root / (meta["recipe_key"] + ".json")
        try:
            with directory_guard(self.root):
                if not has_link(manifest) and time.time() - manifest.stat().st_mtime >= 2:
                    os.utime(manifest)
        except OSError:
            pass
        return raw, meta

    def _cache_files(self):
        files = {}
        with os.scandir(self.root) as entries:
            for entry in entries:
                try:
                    if not entry.name.endswith((".bin", ".json", ".tmp")) or entry.name in {".bin", ".json", ".tmp"}:
                        continue
                    entry_stat = entry.stat(follow_symlinks=False)
                    if (stat.S_ISREG(entry_stat.st_mode) and not entry.is_symlink()
                            and not getattr(entry_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        files[entry.name] = entry_stat
                except OSError:
                    continue
        return files

    def _cache_pairs(self, files, names=None):
        for name in files if names is None else names:
            stat = files[name]
            key = Path(name).stem
            if not name.endswith(".json") or not _CACHE_KEY.fullmatch(key) or stat.st_size > 16384:
                continue
            try:
                manifest = self.root / name
                if has_link(manifest):
                    continue
                with manifest.open("rb") as stream:
                    envelope = json.loads(stream.read(16385))
                data = envelope["data"]
                asset_sha, digest = data["asset_sha256"], data["content_hash"]
                media = f"{key}-{digest}.bin"
                if (
                    not _CACHE_KEY.fullmatch(asset_sha)
                    or not _CACHE_KEY.fullmatch(digest)
                    or data["recipe_key"] != key
                    or checksum({"asset_sha256": asset_sha, "recipe": data["recipe"]}) != key
                    or data["file"] != media
                    or checksum(data) != envelope["checksum"]
                    or media not in files
                    or data["byte_size"] != files[media].st_size
                ):
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                continue
            content = files[media]
            yield asset_sha, name, media, stat.st_size, content.st_size, content.st_ino, content.st_mtime_ns

    def cache_pairs(self, asset_hashes):
        if not asset_hashes or not self.root.is_dir():
            return []
        with directory_guard(self.root):
            return sorted(pair for pair in self._cache_pairs(self._cache_files()) if pair[0] in asset_hashes)

    def _remove_pair(self, pair):
        _, manifest, media, manifest_size, media_size, _, _ = pair
        first, second = self.root / media, self.root / manifest
        if has_link(first) or has_link(second):
            return 0, 0
        try:
            first.unlink()
        except OSError:
            return 0, 0
        try:
            second.unlink()
        except OSError:
            return media_size, self.cache_charge(media_size)
        return media_size + manifest_size, self.cache_charge(media_size) + self.cache_charge(manifest_size)

    def clear_pairs(self, asset_hashes, expected):
        if not self.root.is_dir():
            require(not expected, "COLLECTION_PREVIEW_STALE", "预览缓存已变化，请重新预览。")
            return 0
        lock = self.root / ".cache.lock"
        require(not has_link(lock), "ROOT_POLICY_VIOLATION")
        try:
            with directory_guard(self.root), FileLock(str(lock), timeout=3):
                selected = self.cache_pairs(asset_hashes)
                require(selected == expected, "COLLECTION_PREVIEW_STALE", "预览缓存已变化，请重新预览。")
                return sum(self._remove_pair(pair)[0] for pair in selected)
        except Timeout as exc:
            raise PVIError("RENDITION_CACHE_BUSY", "正在生成预览，请稍后重试。", 409) from exc

    def reclaim_to_limit(self):
        """Enforce the configured quota without generating a new preview."""
        if not self.root.is_dir():
            return 0
        lock = self.root / ".cache.lock"
        require(not has_link(lock), "ROOT_POLICY_VIOLATION")
        with directory_guard(self.root), FileLock(str(lock), timeout=10):
            return self._reserve_cache(0, None)

    def _reserve_cache(self, needed, key):
        # Called under the cross-process write lock. Unknown files count against quota.
        entries = self._cache_files()
        remaining = sum(self.cache_charge(stat.st_size) for stat in entries.values()) + needed - self.cache_bytes
        if remaining <= 0:
            return 0
        # Sort cheap directory metadata first. Opening every manifest under
        # the writer lock can block the next frame for minutes on a full disk.
        names = sorted(
            (name for name in entries if name.endswith(".json") and name[:-5] != key),
            key=lambda name: (entries[name].st_mtime_ns, name),
        )
        candidates = self._cache_pairs(entries, names)
        verified = []
        available = 0
        for pair in candidates:
            verified.append(pair)
            available += self.cache_charge(pair[3]) + self.cache_charge(pair[4])
            if available >= remaining:
                break
        require(available >= remaining, "RENDITION_CACHE_FULL",
                "预览缓存容量已达配置上限；仍可使用已有低档预览", 409)
        released = 0
        # If a verified file is in use, validate the next candidate on demand.
        from itertools import chain
        for pair in chain(verified, candidates):
            size, charge = self._remove_pair(pair)
            released += size
            remaining -= charge
            if remaining <= 0:
                return released
        require(False, "RENDITION_CACHE_FULL", "预览文件正被读取，请稍后重试", 409)

    def generate(self, raw, sha, name, guard=lambda: None, *, frozen=None, on_preview=None):
        from pvi_core.assets.display_source import display_source
        from pvi_core.assets.raster import source_digest
        require(source_digest(raw) == sha, "ASSET_CONTENT_CHANGED")
        current = recipe(name)
        spec = frozen or current
        require(compatible_recipe(spec, current), "RENDITION_REPREPARE_REQUIRED")
        guard()
        # Another process may already have committed this exact recipe.
        # Recheck after obtaining the source and again under the key lock.
        if (self.root / (self.key(sha, name, frozen=spec) + ".json")).is_file():
            try:
                return self.read(sha, name, frozen=spec)[1]
            except (OSError, ValueError, PVIError):
                pass
        with display_source(raw, self.limits.max_pixels, current["edge"]) as (image, _, __):
            return self.generate_image(image, sha, name, guard, frozen=spec, on_preview=on_preview)

    def generate_image(self, source, sha, name, guard=lambda: None, *, frozen=None, on_preview=None):
        current = recipe(name)
        spec = frozen or current
        require(compatible_recipe(spec, current), "RENDITION_REPREPARE_REQUIRED")
        key = self.key(sha, name, frozen=spec)
        with _slots:
            guard()
            with directory_guard(self.root.parent):
                self.root.mkdir(exist_ok=True)
            require(not has_link(self.root / (key + ".lock")), "ROOT_POLICY_VIOLATION")
            with (
                directory_guard(self.root),
                FileLock(str(self.root / (key + ".lock")), timeout=10),
            ):
                try:
                    _, existing = self.read(sha, name, frozen=frozen)
                    return existing
                except (PVIError, OSError, ValueError):
                    pass
                image = ImageOps.exif_transpose(source)
                alpha = image.getchannel("A") if "A" in image.getbands() else None
                if image.mode == "P" and "transparency" in image.info:
                    image = image.convert("RGBA")
                    alpha = image.getchannel("A")
                profile = image.info.get("icc_profile")
                if profile:
                    require(len(profile) <= 4 * 1024**2, "RENDITION_COLOR_INVALID")
                    try:
                        image = ImageCms.profileToProfile(
                            image.convert("RGB") if alpha else image,
                            ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                            ImageCms.createProfile("sRGB"),
                            outputMode="RGB",
                        )
                    except (OSError, ValueError, ImageCms.PyCMSError) as exc:
                        raise PVIError("RENDITION_COLOR_INVALID", "无法读取嵌入色彩配置", 409) from exc
                    if alpha:
                        image.putalpha(alpha)
                else:
                    image = image.convert("RGBA" if alpha else "RGB")
                image.thumbnail((RECIPES[name], RECIPES[name]), Image.Resampling.LANCZOS)
                image.info.clear()  # EXIF orientation/ICC already applied; don't embed stale transforms.

                def encode(fmt, **options):
                    guard()
                    with io.BytesIO() as buffer:
                        image.save(buffer, format=fmt, **options)
                        return buffer.getvalue(), fmt

                # The viewer may consume the corrected, downsampled frame now.
                # Keep these transient bytes out of the versioned codec selection.
                if on_preview is not None:
                    frame = (encode("PNG", compress_level=1) if alpha else
                             encode("JPEG", quality=92, subsampling=0))
                    on_preview(frame[0])
                    del frame
                png = encode("PNG")
                jpeg = None if alpha else encode("JPEG", quality=90, subsampling=0)
                candidates = [png]
                if features.check("webp"):
                    # Spend the full lossless search when it can compete with JPEG.
                    fast = (
                        spec["codec"] == FAST_FIT_CODEC
                        and jpeg is not None
                        and len(png[0]) > 3 * len(jpeg[0])
                    )
                    candidates.append(encode("WEBP", lossless=True, exact=True, method=0 if fast else 4))
                if jpeg is not None:
                    candidates.append(jpeg)
                encoded, fmt = min(candidates, key=lambda candidate: len(candidate[0]))
                require(len(encoded) <= 32 * 1024**2, "MEDIA_RESOURCE_LIMIT")
                digest = hashlib.sha256(encoded).hexdigest()
                filename = f"{key}-{digest}.bin"
                data = {
                    "asset_sha256": sha,
                    "recipe": spec,
                    "recipe_key": key,
                    "content_hash": digest,
                    "width": image.width,
                    "height": image.height,
                    "format": fmt,
                    "byte_size": len(encoded),
                    "file": filename,
                }
                lock = self.root / ".cache.lock"
                require(not has_link(lock), "ROOT_POLICY_VIOLATION")
                @contextmanager
                def stage(content):
                    temp = self.root / (uid() + ".tmp")
                    with temp.open("xb") as stream:
                        try:
                            stream.write(content)
                            stream.flush()
                            os.fsync(stream.fileno())
                        except BaseException:
                            stream.close()
                            temp.unlink(missing_ok=True)
                            raise
                    try:
                        yield temp
                    finally:
                        temp.unlink(missing_ok=True)

                # The expensive payload flush doesn't need global exclusion.
                # Inventory already charges staged payloads and crash remnants.
                guard()
                manifest = canonical({"data": data, "checksum": checksum(data)}).encode()
                with stage(encoded) as payload, FileLock(str(lock), timeout=10):
                    guard()
                    destination = self.root / filename
                    require(not has_link(payload) and not has_link(destination), "ROOT_POLICY_VIOLATION")
                    self._reserve_cache(self.cache_charge(16384), key)
                    guard()
                    os.replace(payload, destination)
                    # Keep the single-temp crash boundary. An incomplete write
                    # must never be visible through a READY manifest.
                    with stage(manifest) as description:
                        target = self.root / (key + ".json")
                        require(not has_link(target), "ROOT_POLICY_VIOLATION")
                        guard()
                        os.replace(description, target)
                return self.metadata(sha, name, frozen=spec)
