"""Local subprocess: coordinates, portraits, CCIP vectors and incremental distances."""

import hashlib
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps
from scipy.cluster.hierarchy import linkage
from scipy.spatial.distance import squareform
from sklearn.cluster import HDBSCAN

from .ccip import box_detector, deepghs, session

WEIGHTS = {
    "face": "403b5bc93b6ff789b7d183418df4a1364049bac00c24acd927604a7ff6891483",
    "anime_person_detection/model.onnx": "6da88929438cd442e31e45ff4f934dd2d7eb9cf7a423c22885d650ee52550f90",
    "ccip_onnx/model_feat.onnx": "4ea118d16496274f4f6e08d3afc768cc592389e8f7f32f8732ce2215c228ac5f",
    "ccip_onnx/model_metrics.onnx": "7e4646fdfbe369ad485b227ec47ac4092c98b8deef3af44e19fdbd8ba7bc25c1",
}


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
    weights = Path(config["weights"])
    for key, expected in WEIGHTS.items():
        path = Path(config["face"]) if key == "face" else weights / key
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                raise ValueError("模型摘要不符: " + key)
    face_detect = box_detector(session(config["face"]), 0.307)
    detect, embed, _ = deepghs(weights)
    faces = []
    with (folder / "new.vec").open("wb") as output:
        for i, asset in enumerate(config["assets"]):
            if (folder / "stop").exists():
                return
            faces.extend(detect_asset(folder, asset, face_detect, detect, embed, output))
            (folder / f"progress-{i + 1}").touch()
    (folder / "detected.json").write_text(json.dumps(faces), encoding="utf8")


def detect_asset(folder, asset, face_detect, detect, embed, output):
    with Image.open(folder / asset) as src:
        rgba = ImageOps.exif_transpose(src).convert("RGBA")
        img = Image.new("RGB", rgba.size, "white")
        img.paste(rgba, mask=rgba.getchannel("A"))
    detected = sorted(tuple(round(v) for v in box) for box in face_detect(img))
    detected = [b for b in detected if b[2] > b[0] and b[3] > b[1]]
    boxes = character_boxes(detected, detect(img)) if detected else []
    for index, (box, vec) in enumerate(zip(detected, embed(img, boxes), strict=True)):
        face_id = f"{asset}-{index + 1}"
        crop = img.crop(box)
        crop.thumbnail((184, 184), Image.Resampling.LANCZOS)
        crop.save(folder / (face_id + ".jpg"), quality=88)
        output.write(np.asarray(vec, dtype="<f4").tobytes())
        yield dict(id=face_id, asset=asset, box=box)


def cluster(folder):
    if (folder / "stop").exists():
        return
    config = json.loads((folder / "request.json").read_text("utf8"))
    old = np.fromfile(folder / "old.vec", dtype="<f4").reshape(-1, 768)
    n = len(old)
    old_dist = np.fromfile(folder / "old.dist", dtype="<f4").reshape(n, n)
    new = np.fromfile(folder / "new.vec", dtype="<f4").reshape(-1, 768)
    metric_path = Path(config["weights"]) / "ccip_onnx/model_metrics.onnx"
    with metric_path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != WEIGHTS["ccip_onnx/model_metrics.onnx"]:
            raise ValueError("模型摘要不符: ccip_onnx/model_metrics.onnx")
    metric = session(metric_path)
    d = np.empty((n + len(new), n + len(new)), dtype="<f4")
    d[:n, :n] = old_dist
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
