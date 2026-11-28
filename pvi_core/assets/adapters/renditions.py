"""Versioned, disposable display renditions. No model preprocessing or source writes."""

import hashlib
import io
import json
import os
from pathlib import Path
from threading import BoundedSemaphore

from filelock import FileLock
from PIL import Image, ImageCms, ImageOps, __version__, features

from pvi_core.assets.adapters.files import has_link
from pvi_core.assets.adapters.scope_files import directory_guard
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import PVIError, uid

RECIPES = {"fit1600": 1600, "fit2560": 2560}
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
        "codec": "MIN_PNG_WEBP_LOSSLESS_JPEG90_444_OPAQUE",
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

    def key(self, sha, name):
        require(
            isinstance(sha, str) and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha),
            "RENDITION_IDENTITY_INVALID",
        )
        return checksum({"asset_sha256": sha, "recipe": recipe(name)})

    def metadata(self, sha, name):
        key = self.key(sha, name)
        missing = {"recipe_id": name, "recipe_key": key, "state": "MISSING"}
        if not self.root.exists():
            return missing
        try:
            with directory_guard(self.root):
                manifest = self.root / (key + ".json")
                require(not has_link(manifest), "RENDITION_CORRUPT")
                if not manifest.exists():
                    return missing
                require(manifest.stat().st_size <= 16384, "RENDITION_CORRUPT")
                envelope = json.loads(manifest.read_text(encoding="utf-8"))
                data = envelope["data"]
                require(
                    checksum(data) == envelope["checksum"]
                    and data["asset_sha256"] == sha
                    and data["recipe"] == recipe(name)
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

    def read(self, sha, name):
        meta = self.metadata(sha, name)
        require(meta["state"] == "READY", "RENDITION_NOT_READY", "屏幕预览尚未准备", 409)
        path = self.root / f"{meta['recipe_key']}-{meta['content_hash']}.bin"
        with directory_guard(self.root):
            require(not has_link(path), "RENDITION_CORRUPT")
            with path.open("rb") as stream:
                raw = stream.read(32 * 1024**2 + 1)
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
        return raw, meta

    def generate(self, raw, sha, name, guard=lambda: None):
        require(hashlib.sha256(raw).hexdigest() == sha, "ASSET_CONTENT_CHANGED")
        with Image.open(io.BytesIO(raw)) as image:
            require(
                image.width * image.height <= self.limits.max_pixels and getattr(image, "n_frames", 1) == 1,
                "RENDITION_INPUT_UNSUPPORTED",
            )
            return self.generate_image(image, sha, name, guard)

    def generate_image(self, source, sha, name, guard=lambda: None):
        key = self.key(sha, name)
        with _slots:
            guard()
            with directory_guard(self.root.parent):
                self.root.mkdir(exist_ok=True)
            require(not has_link(self.root / (key + ".lock")), "ROOT_POLICY_VIOLATION")
            require(not has_link(self.root / ".cache.lock"), "ROOT_POLICY_VIOLATION")
            with (
                directory_guard(self.root),
                FileLock(str(self.root / ".cache.lock"), timeout=10),
                FileLock(str(self.root / (key + ".lock")), timeout=10),
            ):
                try:
                    _, existing = self.read(sha, name)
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
                best = None
                for fmt, options in [("PNG", {}), ("WEBP", {"lossless": True, "exact": True})] + (
                    [] if alpha else [("JPEG", {"quality": 90, "subsampling": 0})]
                ):
                    if fmt == "WEBP" and not features.check("webp"):
                        continue
                    guard()
                    buffer = io.BytesIO()
                    image.save(buffer, format=fmt, **options)
                    encoded = buffer.getvalue()
                    if best is None or len(encoded) < len(best[0]):
                        best = (encoded, fmt)
                encoded, fmt = best
                require(len(encoded) <= 32 * 1024**2, "MEDIA_RESOURCE_LIMIT")
                digest = hashlib.sha256(encoded).hexdigest()
                filename = f"{key}-{digest}.bin"
                data = {
                    "asset_sha256": sha,
                    "recipe": recipe(name),
                    "recipe_key": key,
                    "content_hash": digest,
                    "width": image.width,
                    "height": image.height,
                    "format": fmt,
                    "byte_size": len(encoded),
                    "file": filename,
                }
                used = sum(
                    p.stat().st_size
                    for p in self.root.iterdir()
                    if p.suffix in {".bin", ".json", ".tmp"} and p.is_file()
                )
                require(
                    used + len(encoded) + 16384 <= self.cache_bytes,
                    "RENDITION_CACHE_FULL",
                    "预览缓存容量已达配置上限；仍可使用已有低档预览",
                    409,
                )
                guard()
                for target, content in [
                    (self.root / filename, encoded),
                    (
                        self.root / (key + ".json"),
                        canonical({"data": data, "checksum": checksum(data)}).encode(),
                    ),
                ]:
                    temporary = self.root / (uid() + ".tmp")
                    try:
                        require(not has_link(target), "ROOT_POLICY_VIOLATION")
                        with temporary.open("xb") as stream:
                            stream.write(content)
                            stream.flush()
                            os.fsync(stream.fileno())
                        guard()
                        os.replace(temporary, target)
                    finally:
                        temporary.unlink(missing_ok=True)
                return self.metadata(sha, name)
