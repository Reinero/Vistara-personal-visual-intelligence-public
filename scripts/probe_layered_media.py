"""Synthetic derived-image/input-tensor probe; no production models, photos or GPU.

Calls the real preprocessing paths. WD's session is an input-capture stub: output
scores are deliberately not measured or described as model quality evidence.
"""

import hashlib
import io
import json
import platform
import time
from importlib.metadata import version
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageOps

from pvi_core.vision.adapters.onnx_tagger import OnnxTagger
from pvi_core.vision.adapters.pixai_tagger import preprocess_image


def encode(image, fmt="PNG", **options):
    output = io.BytesIO()
    image.save(output, format=fmt, **options)
    return output.getvalue()


def opaque(image):
    rgba = image.convert("RGBA")
    result = Image.new("RGBA", image.size, "white")
    result.alpha_composite(rgba)
    return result.convert("RGB")


def samples():
    rng = np.random.default_rng(731)
    noise = Image.fromarray(rng.integers(0, 256, (1200, 1800, 3), dtype=np.uint8))
    yield "texture", noise
    line = Image.new("RGB", (1800, 1200), "white")
    draw = ImageDraw.Draw(line)
    for x in range(0, 1800, 3):
        draw.line((x, 0, x, 1200), fill=(x % 256, 0, 160))
    for y in range(10, 1200, 25):
        draw.text((13, y), "small text 0123456789 outfit accessory", fill="black")
    yield "fine_lines_text", line
    alpha = Image.new("RGBA", (1200, 1800), (0, 0, 0, 0))
    draw = ImageDraw.Draw(alpha)
    for x in range(0, 1000, 13):
        draw.ellipse((x, x // 2, x + 200, x // 2 + 700), fill=(200, x % 255, 60, 100))
    yield "alpha_portrait", alpha
    flat = Image.new("RGB", (2400, 1600), "#4d81ba")
    draw = ImageDraw.Draw(flat)
    draw.rectangle((400, 200, 1700, 1300), fill="#eac89d")
    draw.ellipse((800, 300, 1300, 900), fill="#242424")
    yield "flat_illustration", flat


def wd_input(raw):
    class Capture:
        def run(self, _, inputs):
            self.input = next(iter(inputs.values())).copy()
            return [np.zeros((1, 1), dtype=np.float32)]

    adapter = OnnxTagger.__new__(OnnxTagger)
    adapter.m = {
        "preprocess": {"size": 448, "color": "BGR", "normalization": "RAW255", "layout": "NHWC"},
        "output_dimension": 1,
    }
    adapter.input, adapter.session = "input", Capture()
    adapter.predict(raw)
    return adapter.session.input


def model_inputs(raw):
    return {"wd_448": wd_input(raw), "pixai_1008": preprocess_image(raw, 1008).numpy()}


def delta(a, b):
    d = np.abs(a.astype(np.float64) - b.astype(np.float64))
    return {
        "exact": bool(np.array_equal(a, b)),
        "exact_bytes": bool(
            a.dtype == b.dtype and a.shape == b.shape and a.tobytes(order="C") == b.tobytes(order="C")
        ),
        "mean_abs": float(d.mean()),
        "max_abs": float(d.max()),
        "fraction_changed": float(np.mean(d > 1e-6)),
    }


def main():
    report = {
        "date": "2026-11-02",
        "scope": "four deterministic generated images; actual adapter preprocessing only; no weights, logits, accuracy, GPU or real library",
        "python": platform.python_version(),
        "versions": {n: version(n) for n in ("numpy", "Pillow", "torch", "torchvision")},
        "samples": [],
    }
    for name, source in samples():
        raw = encode(source)
        before = hashlib.sha256(raw).hexdigest()
        baseline = model_inputs(raw)
        row = {
            "name": name,
            "original_size": list(source.size),
            "original_bytes": len(raw),
            "original_sha256": before,
            "variants": [],
            "exact_input_cache": {},
            "compressed_exact_input_cache": {},
        }
        for edge, fmt, quality in [
            (512, "PNG", None),
            (1600, "PNG", None),
            (1600, "JPEG", 90),
            (1600, "JPEG", 75),
            (1600, "WEBP", None),
            (2560, "JPEG", 90),
        ]:
            image = ImageOps.exif_transpose(source).copy()
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            if fmt == "JPEG":
                image = opaque(image)
            start = time.perf_counter()
            value = encode(
                image,
                fmt,
                **(
                    {"lossless": True, "exact": True}
                    if fmt == "WEBP"
                    else {"quality": quality, "subsampling": 0}
                    if quality
                    else {}
                ),
            )
            encoded_ms = (time.perf_counter() - start) * 1000
            inputs = model_inputs(value)
            row["variants"].append(
                {
                    "edge": edge,
                    "format": fmt,
                    "quality": quality,
                    "size": list(image.size),
                    "bytes": len(value),
                    "pixel_reservation_bytes": image.width * image.height * 4,
                    "encode_ms_single": encoded_ms,
                    "sha256": hashlib.sha256(value).hexdigest(),
                    "input_delta": {key: delta(baseline[key], inputs[key]) for key in baseline},
                }
            )
        for key, value in baseline.items():
            stored = io.BytesIO()
            np.save(stored, value, allow_pickle=False)
            restored = np.load(io.BytesIO(stored.getvalue()), allow_pickle=False)
            assert np.array_equal(restored, value)
            assert (
                restored.dtype == value.dtype
                and restored.shape == value.shape
                and restored.tobytes(order="C") == value.tobytes(order="C")
            )
            row["exact_input_cache"][key] = {
                "shape": list(value.shape),
                "dtype": str(value.dtype),
                "bytes": len(stored.getvalue()),
                "sha256": hashlib.sha256(stored.getvalue()).hexdigest(),
                **delta(value, restored),
            }
        for key, value in baseline.items():
            packed = io.BytesIO()
            np.savez_compressed(packed, input=value)
            with np.load(io.BytesIO(packed.getvalue()), allow_pickle=False) as archive:
                restored = archive["input"]
            equality = delta(value, restored)
            assert equality["exact_bytes"]
            row["compressed_exact_input_cache"][key] = {
                "bytes": len(packed.getvalue()),
                "sha256": hashlib.sha256(packed.getvalue()).hexdigest(),
                **equality,
            }
        # WD's pre-normalization model input is integer RGB/BGR; lossless PNG can preserve it.
        wd_rgb = baseline["wd_448"][0, :, :, ::-1].astype(np.uint8)
        wd_png = encode(Image.fromarray(wd_rgb))
        row["wd_model_ready_lossless_png"] = {
            "bytes": len(wd_png),
            **delta(baseline["wd_448"], wd_input(wd_png)),
        }
        assert row["wd_model_ready_lossless_png"]["exact"]
        # PixAI resizes in floating-point tensor space; rounding to PNG is not exact.
        pixai_rgb = (
            np.clip((baseline["pixai_1008"][0].transpose(1, 2, 0) + 1) * 127.5, 0, 255)
            .round()
            .astype(np.uint8)
        )
        pixai_png = encode(Image.fromarray(pixai_rgb))
        row["pixai_model_ready_8bit_png"] = delta(
            baseline["pixai_1008"], preprocess_image(pixai_png, 1008).numpy()
        )
        row["pixai_model_ready_8bit_png"]["bytes"] = len(pixai_png)
        assert hashlib.sha256(raw).hexdigest() == before
        report["samples"].append(row)
    report["source_sha256"] = {
        p.resolve().relative_to(Path.cwd()).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (
            Path(__file__),
            Path("pvi_core/vision/adapters/pixai_tagger.py"),
            Path("pvi_core/vision/adapters/onnx_tagger.py"),
        )
    }
    Path("docs/reports/Layered-Media-Preprocessing-Probe.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            [
                {
                    "name": s["name"],
                    "cache_exact": all(v["exact"] for v in s["exact_input_cache"].values()),
                    "wd_png_exact": s["wd_model_ready_lossless_png"]["exact"],
                    "pixai_png_exact": s["pixai_model_ready_8bit_png"]["exact"],
                }
                for s in report["samples"]
            ]
        )
    )


if __name__ == "__main__":
    main()
