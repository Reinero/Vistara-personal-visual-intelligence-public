"""Local subprocess: coordinates, portraits, CCIP vectors and incremental distances."""

import base64
import hashlib
import json
import sys
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from io import BytesIO
from itertools import islice
from threading import Lock
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from pvi_core.assets.external_decode_cache import model_decode_cache
from pvi_core.assets.raster import INLINE_SOURCE_BYTES, MODEL_EDGE, DiskRaster, model_source

from .ccip import box_detector, deepghs, detector_input, session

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
                face_detect = box_detector(session(config["face"]), 0.307)
                detect, embed, _ = deepghs(weights)
                models = face_detect, detect, embed
            return models

    faces = []
    hashes = config.get("source_hashes", {})

    # Keep at most two decoded sources in flight; commit vectors in frozen asset order.
    def process(asset):
        receipt = folder / (asset + ".detection")
        if receipt.is_file():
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
                    return items, vectors, True
            except (OSError, ValueError, KeyError, TypeError):
                pass
        face_detect, detect, embed = get_models()
        vectors = BytesIO()
        scope = model_decode_cache(folder.parent.parent) if config.get("share_model_decodes") else nullcontext()
        with scope:
            items = list(detect_asset(folder, asset, face_detect, detect, embed, vectors, hashes))
        data = vectors.getvalue()
        tmp = receipt.with_suffix(".detecting")
        tmp.write_text(json.dumps({"digest": hashes.get(asset), "faces":items, "vector_hash":hashlib.sha256(data).hexdigest(),
                                   "vectors":base64.b64encode(data).decode("ascii")}))
        tmp.replace(receipt)
        return items, data, False

    assets = iter(config["assets"])
    with ThreadPoolExecutor(max_workers=2) as pool, (folder / "new.vec").open("wb") as output:
        pending = deque(pool.submit(process, asset) for asset in islice(assets, 2))
        completed = reused = 0
        while pending:
            items, vectors, cached = pending.popleft().result()
            reused += int(cached)
            output.write(vectors)
            faces.extend(items)
            completed += 1
            marker = folder / "detected-progress.tmp"
            marker.write_text(f"{len(faces)} {reused}")
            marker.replace(folder / f"progress-{completed}")
            asset = next(assets, None)
            if asset is not None and not (folder / "stop").exists():
                pending.append(pool.submit(process, asset))
    (folder / "detect-stats.json").write_text(json.dumps({"completed": completed, "faces": len(faces), "resumed_detected": reused, "inferred_this_run": completed - reused}))
    (folder / "detected.json").write_text(json.dumps(faces), encoding="utf8")


def detect_asset(folder, asset, face_detect, detect, embed, output, hashes):
    raw, edge = staged_model_input(folder, asset, hashes)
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


def cluster(folder):
    from scipy.cluster.hierarchy import linkage
    from scipy.spatial.distance import squareform
    from sklearn.cluster import HDBSCAN

    if (folder / "stop").exists():
        return
    config = json.loads((folder / "request.json").read_text("utf8"))
    old = np.fromfile(folder / "old.vec", dtype="<f4").reshape(-1, 768)
    n = len(old)
    old_dist = folder / "old.dist"
    if old_dist.stat().st_size != 4 * n * n:
        raise ValueError("既有人物距离矩阵与观测数不一致")
    new = np.fromfile(folder / "new.vec", dtype="<f4").reshape(-1, 768)
    metric_path = Path(config["weights"]) / "ccip_onnx/model_metrics.onnx"
    with metric_path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != WEIGHTS["ccip_onnx/model_metrics.onnx"]:
            raise ValueError("模型摘要不符: ccip_onnx/model_metrics.onnx")
    metric = session(metric_path)
    d = np.empty((n + len(new), n + len(new)), dtype="<f4")
    if n:
        d[:n, :n] = np.memmap(old_dist, dtype="<f4", mode="r", shape=(n, n))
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
    tree = linkage(squareform(d), method="complete").tolist() if len(d) > 1 else []
    density = (
        HDBSCAN(metric="precomputed", min_cluster_size=3, min_samples=2).fit_predict(d.astype(float)).tolist()
        if len(d) >= 3
        else [-1] * len(d)
    )
    d.tofile(folder / "new.dist")
    (folder / "result.json").write_text(json.dumps(dict(tree=tree, density=density)), encoding="utf8")


if __name__ == "__main__":
    {"detect": detect_faces, "cluster": cluster}[sys.argv[2]](Path(sys.argv[1]))
