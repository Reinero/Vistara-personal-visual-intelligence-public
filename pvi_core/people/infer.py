"""Local subprocess: coordinates, portraits, CCIP vectors and incremental distances."""

import base64
import hashlib
import json
import sqlite3
import sys
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from io import BytesIO
from itertools import islice
from pathlib import Path
from threading import Lock

import numpy as np
from PIL import Image, ImageOps

from pvi_core.assets.external_decode_cache import model_decode_cache
from pvi_core.assets.raster import INLINE_SOURCE_BYTES, MODEL_EDGE, DiskRaster, model_source
from pvi_core.assets.source_io import stream_verified_source

from . import receipts
from .capacity import check_staging
from .ccip import detector_input, session
from .detection_device import DetectionModels
from .distances import read_square

WEIGHTS = {
    "face": "403b5bc93b6ff789b7d183418df4a1364049bac00c24acd927604a7ff6891483",
    "anime_person_detection/model.onnx": "6da88929438cd442e31e45ff4f934dd2d7eb9cf7a423c22885d650ee52550f90",
    "ccip_onnx/model_feat.onnx": "4ea118d16496274f4f6e08d3afc768cc592389e8f7f32f8732ce2215c228ac5f",
    "ccip_onnx/model_metrics.onnx": "7e4646fdfbe369ad485b227ec47ac4092c98b8deef3af44e19fdbd8ba7bc25c1",
}


def original_box(box, rendered, original):
    if original is None or rendered == original:
        return box
    width, height = original
    sx, sy = width / rendered[0], height / rendered[1]
    left, top, right, bottom = box
    return (
        max(0, min(width, round(left * sx))),
        max(0, min(height, round(top * sy))),
        max(0, min(width, round(right * sx))),
        max(0, min(height, round(bottom * sy))),
    )



def staged_model_input(folder, asset, hashes):
    path = folder / asset
    size = path.stat().st_size
    if size <= INLINE_SOURCE_BYTES:
        return path.read_bytes(), MODEL_EDGE
    return DiskRaster(path, size, hashes[asset]), 4096

# Two concurrent image decodes may each hold this many encoded bytes in RAM.
INPUT_MEMORY_BYTES = INLINE_SOURCE_BYTES


@contextmanager
def bounded_input(folder, asset, source, maximum, disk_slot):
    path, root = Path(source["normalized_path"]), Path(source["root"])
    size = source["size"]
    expected = source["sha256"]
    if type(size) is not int or not 0 < size <= maximum:
        raise ValueError("人物源文件大小超过当前限额")
    # Reuse a staged legacy original when available. Verify its digest before
    # inference so the legacy receipt alone cannot authorize changed bytes.
    legacy = folder / asset
    saved = legacy.is_file()
    if saved:
        path, root = legacy, folder
    edge = MODEL_EDGE if size <= INLINE_SOURCE_BYTES else 4096
    if size <= INPUT_MEMORY_BYTES:
        with BytesIO() as output:
            info, _ = stream_verified_source(path, root, size, expected=expected, output=output)
            yield (output.getvalue(), edge), (0 if saved else info.st_size), saved, 0
        return
    with disk_slot:
        if saved:
            info, _ = stream_verified_source(path, root, size, expected=expected)
            # The worker-owned workspace is held for the life of this task.
            yield (DiskRaster(path, info.st_size, expected), edge), 0, True, 0
            return
        check_staging(folder, size)
        part = folder / "model-input.tmp"
        try:
            with part.open("wb") as output:
                info, digest = stream_verified_source(path, root, size, expected=expected, output=output)
            yield (DiskRaster(part, info.st_size, digest), edge), info.st_size, False, info.st_size
        finally:
            part.unlink(missing_ok=True)


def character_boxes(faces, people):
    matches = []
    for i, (left, top, right, bottom) in enumerate(faces):
        face_area = (right - left) * (bottom - top)
        for j, (x, y, u, v) in enumerate(people):
            overlap = max(0, min(right, u) - max(left, x)) * max(0, min(bottom, v) - max(top, y))
            coverage = overlap / face_area
            if coverage >= 0.8:
                matches.append((-coverage, (u - x) * (v - y), i, j))
    boxes = list(faces)
    assigned, used = set(), set()
    for _, __, i, j in sorted(matches):
        if i not in assigned and j not in used:
            boxes[i] = people[j]
            assigned.add(i)
            used.add(j)
    return boxes


def detect_faces(folder):
    config = json.loads((folder / "request.json").read_text("utf8"))
    model_lock = Lock()
    models = None

    def get_models():
        nonlocal models
        with model_lock:
            if models is None:
                weights = Path(config["weights"])
                for key, expected in WEIGHTS.items():
                    path = Path(config["face"]) if key == "face" else weights / key
                    with path.open("rb") as f:
                        if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                            raise ValueError("模型摘要不符: " + key)
                models = DetectionModels(config)
            return models

    faces = []
    hashes = config.get("source_hashes", {})
    sources = config.get("sources")
    cache = config.get("receipt_root")
    version = receipts.recipe(WEIGHTS)
    disk_slot = Lock()
    if sources is not None:
        (folder / "model-input.tmp").unlink(missing_ok=True)

    # Keep at most two decoded sources in flight; commit vectors in frozen asset order.
    def process(asset):
        if cache:
            source = sources[asset]
            dimensions = source["width"], source["height"]
            cached = receipts.restore(cache, version, asset, hashes[asset], dimensions, folder)
            if cached is not None:
                # Reject a path replaced outside the catalogue, including zero-face hits.
                stream_verified_source(Path(source["normalized_path"]), Path(source["root"]),
                                       source["size"], expected=hashes[asset])
                return *cached, True, source["size"], False, 0, False
        receipt = folder / (asset + ".detection")
        if not cache and receipt.is_file():
            try:
                saved = json.loads(receipt.read_bytes())
                items = saved["faces"]
                vectors = base64.b64decode(saved["vectors"], validate=True)
                valid = (saved["digest"] == hashes.get(asset)
                         and len(vectors) == len(items) * 768 * 4
                         and hashlib.sha256(vectors).hexdigest() == saved["vector_hash"]
                         and all(face["asset"] == asset and face["id"] == f"{asset}-{i}"
                                 and (folder / (face["id"] + ".jpg")).is_file()
                                 for i, face in enumerate(items, 1)))
                if valid:
                    if sources is not None:
                        (folder / asset).unlink(missing_ok=True)
                        (folder / (asset + ".source")).unlink(missing_ok=True)
                    return items, vectors, True, 0, False, 0, False
            except (OSError, ValueError, KeyError, TypeError):
                pass
        device = get_models()

        def infer_input(model_input):
            def run(face_detect, detect, embed):
                vectors = BytesIO()
                items = list(detect_asset(folder, asset, face_detect, detect, embed, vectors, hashes,
                                          model_input=model_input))
                return items, vectors.getvalue()
            return device.run(run)

        scope = model_decode_cache(folder.parent.parent) if config.get("share_model_decodes") else nullcontext()
        read_bytes = disk_bytes = 0
        staged = False
        with scope:
            if sources is None:
                (items, data), gpu = infer_input(staged_model_input(folder, asset, hashes))
            else:
                with bounded_input(folder, asset, sources[asset], config["max_source_bytes"], disk_slot) as (
                    model_input, read_bytes, staged, disk_bytes
                ):
                    (items, data), gpu = infer_input(model_input)
        record = {"digest": hashes.get(asset), "faces":items, "vector_hash":hashlib.sha256(data).hexdigest(),
                  "vectors":base64.b64encode(data).decode("ascii")}
        if cache:
            crops = [(folder / (face["id"] + ".jpg")).read_bytes() for face in items]
            receipts.save(cache, version, asset, record, crops, dimensions)
        else:
            tmp = receipt.with_suffix(".detecting")
            tmp.write_text(json.dumps(record))
            tmp.replace(receipt)
        if staged:
            (folder / asset).unlink(missing_ok=True)
            (folder / (asset + ".source")).unlink(missing_ok=True)
        return items, data, False, read_bytes, staged, disk_bytes, gpu

    assets = iter(config["assets"])
    with ThreadPoolExecutor(max_workers=2) as pool, (folder / "new.vec").open("wb") as output:
        pending = deque(pool.submit(process, asset) for asset in islice(assets, 2))
        completed = reused = reads = read_bytes = reused_inputs = peak = gpu_images = 0
        while pending:
            items, vectors, cached, amount, staged, disk_bytes, gpu = pending.popleft().result()
            gpu_images += int(gpu)
            reads += int(amount > 0)
            read_bytes += amount
            reused_inputs += int(staged)
            peak = max(peak, disk_bytes)
            reused += int(cached)
            output.write(vectors)
            faces.extend(items)
            completed += 1
            marker = folder / "detected-progress.tmp"
            marker.write_text(f"{len(faces)} {reused} {reads} {read_bytes} {peak} {reused_inputs} {gpu_images}")
            marker.replace(folder / f"progress-{completed}")
            asset = next(assets, None)
            if asset is not None and not (folder / "stop").exists():
                pending.append(pool.submit(process, asset))
    (folder / "detect-stats.json").write_text(json.dumps({
        "completed": completed, "faces": len(faces), "resumed_detected": reused,
        "gpu_images": gpu_images, "cpu_images": completed - reused - gpu_images,
        "inferred_this_run": completed - reused, "read_this_run": reads,
        "read_bytes_this_run": read_bytes, "peak_input_staging_bytes": peak,
        "resumed_prepared": reused_inputs,
    }))
    (folder / "detected.json").write_text(json.dumps(faces), encoding="utf8")


def detect_asset(folder, asset, face_detect, detect, embed, output, hashes, *, model_input=None):
    raw, edge = model_input if model_input is not None else staged_model_input(folder, asset, hashes)
    with model_source(raw, edge=edge) as (src, original):
        oriented = ImageOps.exif_transpose(src)
        if oriented.mode == "RGB" and "transparency" not in oriented.info:
            img = oriented
            # Derived portraits inherit pixels, not source comments or EXIF.
            img.info.clear()
        else:
            rgba = oriented.convert("RGBA")
            img = Image.new("RGB", rgba.size, "white")
            img.paste(rgba, mask=rgba.getchannel("A"))
    prepared = detector_input(img)
    detected = sorted(tuple(round(v) for v in box) for box in face_detect(img, prepared))
    detected = [b for b in detected if b[2] > b[0] and b[3] > b[1]]
    boxes = character_boxes(detected, detect(img, prepared)) if detected else []
    for index, (box, vec) in enumerate(zip(detected, embed(img, boxes), strict=True)):
        face_id = f"{asset}-{index + 1}"
        crop = img.crop(box)
        crop.thumbnail((184, 184), Image.Resampling.LANCZOS)
        crop.save(folder / (face_id + ".jpg"), quality=88)
        output.write(np.asarray(vec, dtype="<f4").tobytes())
        yield dict(id=face_id, asset=asset, box=original_box(box, img.size, original))


def exact_distances(folder):
    config = json.loads((folder / "request.json").read_text("utf8"))
    old = np.fromfile(folder / "old.vec", dtype="<f4").reshape(-1, 768)
    n = len(old)
    new = np.fromfile(folder / "new.vec", dtype="<f4").reshape(-1, 768)
    metric_path = Path(config["weights"]) / "ccip_onnx/model_metrics.onnx"
    with metric_path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != WEIGHTS["ccip_onnx/model_metrics.onnx"]:
            raise ValueError("模型摘要不符: ccip_onnx/model_metrics.onnx")
    metric = session(metric_path)
    d = np.empty((n + len(new), n + len(new)), dtype="<f4")
    if n:
        with closing(sqlite3.connect(config["database"] + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            revision = db.execute("SELECT revision FROM people_index").fetchone()[0]
            if revision != config["distance_revision"] or n != config["distance_extent"]:
                raise ValueError("既有人物距离矩阵与观测数不一致")
            read_square(db, config["distance_table"], config["distance_base"], n, d.ravel(), stride=len(d))
    if len(new):
        # Rectangular equivalent of the pinned CCIP ONNX metric's normalized matmul.
        def unit(x):
            return x / np.linalg.norm(x, axis=1, keepdims=True)

        cross = np.clip(
            (29.18642234802246 - (unit(old) * 29.186418533325195) @ unit(new).T) / 58.37284469604492, 0, 1
        )
        d[:n, n:] = cross
        d[n:, :n] = cross.T
        block = metric.run(None, {"input": new})[0]
        d[n:, n:] = (block + block.T) / 2
        np.fill_diagonal(d, 0)
    if not np.isfinite(d).all():
        raise ValueError("特征或距离无效")
    return d, n


def write_distance_rows(folder, distances, start):
    with (folder / "new.rows").open("wb") as output:
        for row in range(start, len(distances)):
            output.write(distances[row, :row + 1].tobytes())


def cluster(folder):
    from scipy.cluster.hierarchy import linkage
    from scipy.spatial.distance import squareform
    from sklearn.cluster import HDBSCAN

    if (folder / "stop").exists():
        return
    d, n = exact_distances(folder)
    tree = linkage(squareform(d), method="complete").tolist() if len(d) > 1 else []
    density = (
        HDBSCAN(metric="precomputed", min_cluster_size=3, min_samples=2).fit_predict(d.astype(float)).tolist()
        if len(d) >= 3
        else [-1] * len(d)
    )
    write_distance_rows(folder, d, n)
    (folder / "result.json").write_text(json.dumps(dict(tree=tree, density=density)), encoding="utf8")


if __name__ == "__main__":
    from .bounded_cluster import cluster as bounded_cluster
    folder, phase = Path(sys.argv[1]), sys.argv[2]
    try:
        {"detect": detect_faces, "cluster": cluster, "bounded": bounded_cluster}[phase](folder)
    except Exception as error:
        (folder / "failure.json").write_text(json.dumps({
            "phase": phase, "exception": type(error).__name__,
            "code": getattr(error, "code", "PEOPLE_CAPACITY_EXCEEDED" if isinstance(error, MemoryError)
                            else "PEOPLE_MODEL_FAILED" if phase == "detect" else "PEOPLE_CLUSTER_FAILED"),
        }), encoding="utf8")
        raise
