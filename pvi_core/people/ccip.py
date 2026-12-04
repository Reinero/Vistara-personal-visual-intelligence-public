"""Frozen ONNX preprocessing shared with the offline pilot."""

import numpy as np
from PIL import Image


def session(path, *, cuda=False):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    if not cuda:
        return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    result = ort.InferenceSession(str(path), options, providers=[
        ("CUDAExecutionProvider", {"device_id": 0, "use_tf32": 0, "cudnn_conv_algo_search": "HEURISTIC"}),
        "CPUExecutionProvider",
    ])
    if result.get_providers()[0] != "CUDAExecutionProvider":
        raise RuntimeError("ONNX Runtime could not activate CUDA")
    result.disable_fallback()
    return result


def detector_input(image):
    scale = 640 / max(image.size)
    w, h = (max(1, round(v * scale)) for v in image.size)
    ox, oy = (640 - w) // 2, (640 - h) // 2
    canvas = Image.new("RGB", (640, 640), (114, 114, 114))
    canvas.paste(image.resize((w, h), Image.Resampling.BILINEAR), (ox, oy))
    data = np.asarray(canvas, dtype=np.float32).transpose(2, 0, 1)[None] / 255
    return data, scale, ox, oy


def box_detector(detector, threshold, on_call=None):
    def detect(image, prepared=None):
        data, scale, ox, oy = detector_input(image) if prepared is None else prepared
        if on_call:
            on_call("detect")
        rows = detector.run(None, {"images": data})[0][0]
        if rows.shape[0] == 5:
            rows = rows.T
        assert rows.shape[1] == 5, rows.shape
        rows = rows[rows[:, 4] >= threshold]
        boxes = []
        for x, y, bw, bh, score in rows[np.argsort(-rows[:, 4])]:
            box = np.array([x - bw / 2 - ox, y - bh / 2 - oy, x + bw / 2 - ox, y + bh / 2 - oy]) / scale
            box = np.clip(box, [0] * 4, [image.width, image.height] * 2)
            area = np.prod(box[2:] - box[:2])
            if area <= 0:
                continue
            for old in boxes:
                overlap = np.prod(np.maximum(0, np.minimum(box[2:], old[2:]) - np.maximum(box[:2], old[:2])))
                if overlap / (area + np.prod(old[2:] - old[:2]) - overlap) > 0.7:
                    break
            else:
                boxes.append(box)
        return [b.tolist() for b in boxes]

    return detect


def deepghs(weights, on_call=None, *, make_session=session):
    detector = make_session(weights / "anime_person_detection/model.onnx")
    feature = make_session(weights / "ccip_onnx/model_feat.onnx")
    metric = None

    detect = box_detector(detector, 0.324, on_call)

    def embed(image, boxes):
        features = []
        for box in boxes:
            crop = image.crop(box).resize((384, 384), Image.Resampling.BILINEAR)
            a = np.asarray(crop) / 255
            a = (a - [0.48145466, 0.4578275, 0.40821073]) / [0.26862954, 0.26130258, 0.27577711]
            if on_call:
                on_call("embed")
            features.append(
                feature.run(
                    None, {feature.get_inputs()[0].name: a.transpose(2, 0, 1)[None].astype("float32")}
                )[0][0]
            )
        return features

    def distances(features):
        nonlocal metric
        if metric is None:
            metric = session(weights / "ccip_onnx/model_metrics.onnx")
        if on_call:
            on_call("metric")
        return metric.run(None, {"input": np.asarray(features, dtype="float32")})[0]

    return detect, embed, distances
