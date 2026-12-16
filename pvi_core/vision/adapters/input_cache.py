"""Disposable exact CPU model inputs. Never an image preview or prediction authority."""

import hashlib
import inspect
import json
import os
import platform
import re
import struct
import sys
import time
import zlib
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path
from threading import BoundedSemaphore

from filelock import FileLock, Timeout
from PIL import Image, features

from pvi_core.assets import jpeg_preview, raster
from pvi_core.assets.external_decode_cache import model_decode_cache
from pvi_core.kernel.model_inputs import validate_evidence
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.vision.tagging import content_identity

MAGIC = b"PVIINPUT1\n"
MAX_FILE = 64 * 1024**2
MAX_HEADER = 16384
INDEX_RESERVE = 65536
OWNED = re.compile(r"^[0-9a-f]{64}\.input$")
_slots = BoundedSemaphore(1)


@lru_cache(maxsize=2)
def implementation_hash(adapter):
    if adapter == "onnx-tagger-v1":
        from pvi_core.vision.adapters.onnx_tagger import preprocess_image

        source = inspect.getsource(preprocess_image)
    else:
        from pvi_core.vision.adapters.pixai_tagger import _preprocess_image, preprocess_image

        source = inspect.getsource(preprocess_image) + inspect.getsource(_preprocess_image)
    source += inspect.getsource(raster) + inspect.getsource(jpeg_preview)
    digest = hashlib.sha256(source.encode()).hexdigest()
    # Pin only byte-equivalent implementations. The P1 guard runs in a
    # desktop rendition thread, never in WD/PixAI model preprocessing.
    # Unknown edits must still mint a new identity (see test_large_jpeg_preview).
    return {
        "0c41038a1134cd0db61072d7ed6f28e025209d46a435dc42d877949341ccee35":
            "813b8e249d66257b12ea531cfd4c00965f6ff265a1fffa19a8140704c03359a8",
        "39f727ec80b970b7c0edd19ecee46582098a3655a2f62e161392fcbacb57ccc7":
            "6a52c4eca872d876ceb1ddccb803767e8598220515341532c110d2ef473b6ad8",
        # T01 only changed the converter heap budget.
        "f5f4acb73440c67f48754cce4b9483ecf1843761bb42cbe16f3e604dbf7df2e8":
            "813b8e249d66257b12ea531cfd4c00965f6ff265a1fffa19a8140704c03359a8",
        "2d10af2faa181fb4529c967688728912cb322ec54a93767d5f07ba5b6b03a55d":
            "6a52c4eca872d876ceb1ddccb803767e8598220515341532c110d2ef473b6ad8",
    }.get(digest, digest)


@lru_cache(maxsize=8)
def _package_versions(names, package_version, ort_version):
    # A prediction interpreter has fixed installed distributions. Decoder
    # identity and mutable torch settings still get checked for each input.
    return tuple((name, ort_version(name) if name == "onnxruntime" else package_version(name)) for name in names)


def input_identity(raw, manifest):
    import numpy as np

    from pvi_core.vision.wd_execution import input_runtime_versions, runtime_version

    require(
        isinstance(raw, raster.DiskRaster) or len(raw) <= raster.INLINE_SOURCE_BYTES,
        "PREDICTION_INPUT_UNSUPPORTED",
    )
    raster.raster_format(raw)
    adapter, p = manifest["adapter_id"], manifest["preprocess"]
    require(adapter in {"onnx-tagger-v1", "pixai-local-v1"}, "MODEL_MANIFEST_INVALID")
    size = p["size"]
    require(type(size) is int and 32 <= size <= 2048, "MODEL_MANIFEST_INVALID")
    layout = "NCHW" if adapter == "pixai-local-v1" else p["layout"]
    require(layout in {"NHWC", "NCHW"}, "MODEL_MANIFEST_INVALID")
    names = tuple(sorted(set(manifest["runtime_versions"]) | {"numpy", "Pillow"}))
    runtime = dict(_package_versions(names, version, runtime_version))
    require(all(runtime[k] == v for k, v in input_runtime_versions(manifest).items()), "MODEL_RUNTIME_MISMATCH")
    runtime.update(
        python=platform.python_version(),
        machine=platform.machine(),
        byteorder=sys.byteorder,
        jpeg=features.version("jpg"),
        webp=features.version("webp"),
        zlib=features.version("zlib"),
        raster_decoder=raster.external_decoder_identity(),
    )
    if adapter == "pixai-local-v1":
        import torch

        require(
            torch.get_default_dtype() == torch.float32,
            "MODEL_RUNTIME_MISMATCH",
            "PixAI CPU预处理要求torch默认float32，禁止缓存掩盖运行环境漂移",
        )
        runtime.update(
            torch_default_dtype=str(torch.get_default_dtype()),
            torch_cpu=torch.backends.cpu.get_cpu_capability(),
            torch_threads=torch.get_num_threads(),
            torch_build=hashlib.sha256(torch.__config__.show().encode()).hexdigest(),
        )
    recipe = {
        "version": "exact-cpu-input-v1",
        "adapter": adapter,
        "preprocess": p,
        "implementation_sha256": implementation_hash(adapter),
        "runtime": runtime,
        "boundary": "CPU_FLOAT32_BEFORE_DEVICE_CAST",
        "dtype": "<f4",
        "layout": layout,
    }
    shape = [1, size, size, 3] if layout == "NHWC" else [1, 3, size, size]
    identity = {
        "asset_sha256": raster.source_digest(raw),
        "model_fingerprint": checksum(content_identity(manifest)),
        "preprocess_fingerprint": checksum(recipe),
        "dtype": "<f4",
        "layout": layout,
        "shape": shape,
    }
    require(np.prod(shape).item() * 4 <= 48 * 1024**2, "PREDICTION_INPUT_UNSUPPORTED")
    return identity, recipe


class ModelInputCache:
    def __init__(self, data_dir, *, enabled=True, max_bytes=1024**3, max_entries=256, ttl_seconds=604800):
        require(
            type(enabled) is bool
            and type(max_bytes) is int
            and max_bytes > 0
            and type(max_entries) is int
            and 1 <= max_entries <= 512
            and type(ttl_seconds) is int
            and ttl_seconds > 0,
            "MODEL_INPUT_CACHE_CONFIG_INVALID",
        )
        self.root = Path(data_dir).absolute() / "model-input-cache"
        self.enabled, self.max_bytes = enabled, max_bytes
        self.max_entries, self.ttl_seconds = max_entries, ttl_seconds
        self.last_status = "UNUSED"

    @staticmethod
    def _array(producer, identity):
        import numpy as np

        try:
            value = np.asarray(producer())
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise PVIError("PREDICTION_INPUT_UNSUPPORTED", "无法预处理原始图片", 422) from exc
        require(
            value.dtype == np.dtype("float32")
            and list(value.shape) == identity["shape"]
            and bool(np.isfinite(value).all()),
            "MODEL_INPUT_INVALID",
        )
        return np.ascontiguousarray(value, dtype="<f4")

    @staticmethod
    def _evidence(array, identity):
        return {
            "format_version": 1,
            **identity,
            "cache_key": checksum(identity),
            "input_sha256": hashlib.sha256(array.tobytes(order="C")).hexdigest(),
        }

    def _read_bytes(self, path, limit):
        require(not has_link(path), "MODEL_INPUT_CACHE_UNSAFE")
        with path.open("rb") as stream:
            info, current = os.fstat(stream.fileno()), path.lstat()
            require(
                info.st_nlink == 1
                and (info.st_dev, info.st_ino) == (current.st_dev, current.st_ino)
                and not has_link(path),
                "MODEL_INPUT_CACHE_UNSAFE",
            )
            require(info.st_size <= limit, "MODEL_INPUT_CACHE_CORRUPT")
            raw = stream.read(limit + 1)
        require(len(raw) <= limit, "MODEL_INPUT_CACHE_CORRUPT")
        return raw

    def _read(self, path, identity, manifest):
        import numpy as np

        data = self._read_bytes(path, MAX_FILE)
        require(data.startswith(MAGIC) and len(data) >= len(MAGIC) + 4, "MODEL_INPUT_CACHE_CORRUPT")
        length = struct.unpack(">I", data[len(MAGIC) : len(MAGIC) + 4])[0]
        require(0 < length <= MAX_HEADER, "MODEL_INPUT_CACHE_CORRUPT")
        offset = len(MAGIC) + 4
        header = json.loads(data[offset : offset + length])
        require(
            set(header) == {"evidence", "recipe"}
            and checksum(header["recipe"]) == identity["preprocess_fingerprint"],
            "MODEL_INPUT_CACHE_CORRUPT",
        )
        proof = validate_evidence(
            header["evidence"], identity["asset_sha256"], identity["model_fingerprint"], manifest
        )
        require(all(proof[k] == v for k, v in identity.items()), "MODEL_INPUT_CACHE_CORRUPT")
        count = int(np.prod(identity["shape"])) * 4
        decoder = zlib.decompressobj()
        raw = decoder.decompress(data[offset + length :], count + 1)
        require(
            len(raw) == count and decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail,
            "MODEL_INPUT_CACHE_CORRUPT",
        )
        require(hashlib.sha256(raw).hexdigest() == proof["input_sha256"], "MODEL_INPUT_CACHE_CORRUPT")
        array = np.frombuffer(raw, dtype="<f4").reshape(identity["shape"])
        require(bool(np.isfinite(array).all()), "MODEL_INPUT_CACHE_CORRUPT")
        return array.copy(order="C"), proof

    def _atomic(self, path, raw):
        require(not has_link(path), "MODEL_INPUT_CACHE_UNSAFE")
        temp = self.root / (uid() + ".tmp")
        created = False
        try:
            with temp.open("xb") as stream:
                created = True
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            if created:
                temp.unlink(missing_ok=True)

    def _index(self):
        path = self.root / "access.json"
        try:
            value = json.loads(self._read_bytes(path, INDEX_RESERVE))
            require(
                set(value) == {"version", "access"}
                and value["version"] == 1
                and isinstance(value["access"], dict),
                "MODEL_INPUT_CACHE_CORRUPT",
            )
            return {
                k: v
                for k, v in value["access"].items()
                if re.fullmatch("[0-9a-f]{64}", k) and type(v) in (int, float) and 0 <= v <= time.time() + 60
            }
        except FileNotFoundError:
            return {}
        except (ValueError, TypeError, KeyError, RecursionError):
            return {}
        except PVIError as exc:
            if exc.code == "MODEL_INPUT_CACHE_UNSAFE":
                raise
            return {}

    def _inventory(self, access):
        now = time.time()
        entries, used = [], 0
        for path in self.root.iterdir():
            require(not has_link(path), "MODEL_INPUT_CACHE_UNSAFE")
            if not path.is_file() or path.name == ".cache.lock":
                continue
            info = path.stat()
            if OWNED.fullmatch(path.name):
                key = path.stem
                last = access.get(key, info.st_mtime)
                if last > now + 60 or now - last > self.ttl_seconds:
                    path.unlink()
                    access.pop(key, None)
                    continue
                entries.append((last, path, info.st_size))
            used += info.st_size  # Includes orphan .tmp and unknown files; never deletes unknown files.
        access_keys = {p.stem for _, p, _ in entries}
        for key in list(access):
            if key not in access_keys:
                del access[key]
        return sorted(entries, key=lambda v: (v[0], v[1].name)), used

    def _save_index(self, access):
        raw = canonical({"version": 1, "access": access}).encode()
        require(len(raw) <= INDEX_RESERVE, "MODEL_INPUT_CACHE_CORRUPT")
        self._atomic(self.root / "access.json", raw)

    def _cached_or_prepare(self, identity, recipe, manifest, producer):
        access = self._index()
        entries, used = self._inventory(access)
        path = self.root / (checksum(identity) + ".input")
        # A reduced configuration applies to reads too, not only future writes.
        # Prefer retaining the requested key, but never exceed the new capacity.
        entries.sort(key=lambda row: (row[1] == path, row[0], row[1].name))
        while entries and (len(entries) > self.max_entries or used + INDEX_RESERVE > self.max_bytes):
            _, old, size = entries.pop(0)
            old.unlink()
            used -= size
            access.pop(old.stem, None)
        index_path = self.root / "access.json"
        if used > self.max_bytes and index_path.exists():
            require(not has_link(index_path), "MODEL_INPUT_CACHE_UNSAFE")
            used -= index_path.stat().st_size
            index_path.unlink()
        entries.sort(key=lambda row: (row[0], row[1].name))
        if path.exists():
            try:
                array, proof = self._read(path, identity, manifest)
                access[path.stem] = time.time()
                try:
                    if used + INDEX_RESERVE <= self.max_bytes:
                        self._save_index(access)
                except (OSError, PVIError):
                    pass  # Valid input is usable even if optional LRU accounting cannot be refreshed.
                self.last_status = "HIT"
                return array, proof
            except PVIError as exc:
                if exc.code == "MODEL_INPUT_CACHE_UNSAFE":
                    raise
            except (OSError, ValueError, TypeError, KeyError, RecursionError, zlib.error, struct.error):
                pass
            # Corrupt owned payload is not evidence. Remove only this non-link cache entry.
            require(not has_link(path), "MODEL_INPUT_CACHE_UNSAFE")
            path.unlink(missing_ok=True)
            entries, used = self._inventory(access)
        array = self._array(producer, identity)
        proof = self._evidence(array, identity)
        self.last_status = "MISS"
        try:
            header = canonical({"evidence": proof, "recipe": recipe}).encode()
            raw = MAGIC + struct.pack(">I", len(header)) + header + zlib.compress(array.tobytes(order="C"))
            require(len(header) <= MAX_HEADER and len(raw) <= MAX_FILE, "MODEL_INPUT_CACHE_CORRUPT")
            while entries and (
                used + len(raw) + INDEX_RESERVE > self.max_bytes or len(entries) >= self.max_entries
            ):
                _, old, size = entries.pop(0)
                old.unlink()
                used -= size
                access.pop(old.stem, None)
            if used + len(raw) + INDEX_RESERVE > self.max_bytes:
                self.last_status = "BYPASS_QUOTA"
                return array, proof
            self._atomic(path, raw)
            access[path.stem] = time.time()
            self._save_index(access)
        except (OSError, PVIError):
            self.last_status = "BYPASS_WRITE"
        return array, proof

    def get_or_prepare(self, raw, manifest, producer):
        with model_decode_cache(self.root.parent, tagger=True):
            return self._prepare(raw, manifest, producer)

    def _prepare(self, raw, manifest, producer):
        identity, recipe = input_identity(raw, manifest)
        with _slots:
            if not self.enabled:
                self.last_status = "DISABLED"
                array = self._array(producer, identity)
                return array, self._evidence(array, identity)
            try:
                if not self.root.parent.exists():
                    with directory_guard(self.root.parent.parent):
                        self.root.parent.mkdir(exist_ok=True)
                with directory_guard(self.root.parent):
                    self.root.mkdir(exist_ok=True)
                with directory_guard(self.root):
                    require(not has_link(self.root / ".cache.lock"), "MODEL_INPUT_CACHE_UNSAFE")
                    with FileLock(str(self.root / ".cache.lock"), timeout=30):
                        return self._cached_or_prepare(identity, recipe, manifest, producer)
            except (OSError, Timeout):
                self.last_status = "BYPASS_IO"
            except PVIError as exc:
                if exc.code not in {
                    "MODEL_INPUT_CACHE_UNSAFE",
                    "ROOT_POLICY_VIOLATION",
                    "PATH_UNREADABLE",
                    "CASE_SENSITIVE_ROOT_UNSUPPORTED",
                }:
                    raise
                self.last_status = "BYPASS_UNSAFE_PATH"
            array = self._array(producer, identity)
            return array, self._evidence(array, identity)
