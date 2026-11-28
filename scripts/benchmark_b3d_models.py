"""Measure production local tagger adapters in separate, disposable runs."""

import argparse
import math
import time
from importlib.metadata import version
from pathlib import Path

import psutil
from PIL import Image, ImageDraw

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from pvi_core.vision.tagging import file_hash
from scripts.tagger_probe_support import ProbeMonitor, atomic_report, check

SIZES = (
    (1024, 768),
    (768, 1280),
    (1920, 1080),
    (1600, 2400),
    (2048, 1536),
    (1080, 1920),
    (3840, 2160),
    (6000, 4000),
)


def generate_samples(folder):
    folder.mkdir()
    samples = []
    for index in range(24):
        width, height = SIZES[index % len(SIZES)]
        alpha = index % 3 == 0
        background = (24 + index * 7, 65, 130, 96) if alpha else (24 + index * 7, 65, 130)
        image = Image.new("RGBA" if alpha else "RGB", (width, height), background)
        draw = ImageDraw.Draw(image)
        draw.rectangle((width // 6, height // 5, width // 2, height * 4 // 5), fill="orange")
        draw.ellipse((width // 3, height // 4, width * 5 // 6, height * 3 // 4), fill="skyblue")
        draw.text((30, 30), f"PVI B3d {index:02}", fill="white")
        path = folder / f"{index:02}.png"
        image.save(path)
        samples.append(
            {"file": path.name, "size": [width, height], "alpha": alpha, "sha256": file_hash(path)}
        )
    return samples


def run(model, manifest_path, output_dir):
    manifest_path = manifest_path.resolve(strict=True)
    output_dir.mkdir(parents=True, exist_ok=False)
    output = output_dir / "report.json"
    report = {
        "model": model,
        "status": "RUNNING",
        "rounds": [],
        "manifest_sha256": file_hash(manifest_path),
        "peak_rss_bytes": 0,
        "rss_sample_seconds": 0.02,
        "input_cache_enabled": False,
    }
    monitor = ProbeMonitor(model, report, output)
    process = psutil.Process()
    monitor.start()
    try:
        monitor.step("sample generation and registration")
        folder = output_dir / "samples"
        samples = generate_samples(folder)
        report["samples"] = samples
        container = build(Settings(data_dir=output_dir / "data"), initialize=True)
        try:
            registered = container.taggers.register(manifest_path)
            with container.store.read() as tx:
                manifest = container.taggers.manifest(tx, registered["fingerprint"])
            check(manifest["adapter_id"] == ("pixai-local-v1" if model == "pixai" else "onnx-tagger-v1"))
            versions = {key: version(key) for key in manifest["runtime_versions"]}
            check(versions == manifest["runtime_versions"], "Runtime versions differ from manifest")
            report.update(
                fingerprint=registered["fingerprint"],
                runtime_versions=versions,
                output_dimension=manifest["output_dimension"],
            )
            cuda = None
            if model == "pixai":
                import torch

                cuda = torch.cuda
                check(manifest["device"] == "cuda:0" and cuda.is_available(), "CUDA:0 required")
                check(list(cuda.get_device_capability(0)) == manifest["cuda_capability"])
                check(cuda.is_bf16_supported() and manifest["dtype"] == "bfloat16")
                report.update(device=cuda.get_device_name(0), dtype=manifest["dtype"])
            else:
                report.update(device="CPUExecutionProvider", dtype="float32")

            def snapshot():
                result = {"rss_bytes": process.memory_info().rss}
                if cuda is not None:
                    result.update(
                        cuda_allocated_bytes=cuda.memory_allocated(0),
                        cuda_reserved_bytes=cuda.memory_reserved(0),
                    )
                return result

            for number in range(3):
                monitor.step(f"round {number + 1} loading")
                row = {"round": number + 1, "before_load": snapshot(), "images": []}
                report["rounds"].append(row)
                if cuda is not None:
                    cuda.reset_peak_memory_stats(0)
                start = time.perf_counter()
                predictor = container.tagging.factory(manifest)
                try:
                    if cuda is not None:
                        cuda.synchronize(0)
                    row.update(load_seconds=time.perf_counter() - start, after_load=snapshot())
                    for sample in samples[number * 8 : (number + 1) * 8]:
                        monitor.step(f"inference {sample['file']}")
                        raw = (folder / sample["file"]).read_bytes()
                        start = time.perf_counter()
                        scores, _ = predictor.predict_with_evidence(raw)
                        elapsed = time.perf_counter() - start
                        check(len(scores) == manifest["output_dimension"] and all(map(math.isfinite, scores)))
                        row["images"].append({"file": sample["file"], "seconds": elapsed, **snapshot()})
                    if cuda is not None:
                        row.update(
                            cuda_peak_allocated_bytes=cuda.max_memory_allocated(0),
                            cuda_peak_reserved_bytes=cuda.max_memory_reserved(0),
                        )
                finally:
                    monitor.step(f"round {number + 1} closing")
                    start = time.perf_counter()
                    predictor.close()
                    del predictor
                    if cuda is not None:
                        cuda.synchronize(0)
                    row["close_seconds"] = time.perf_counter() - start
                time.sleep(2)
                row["after_close_2s"] = snapshot()
            monitor.step("identity recheck")
            container.taggers.verify(manifest)
            check(file_hash(manifest_path) == report["manifest_sha256"])
            check(all(file_hash(folder / row["file"]) == row["sha256"] for row in samples))
            monitor.stop()
            report.update(status="PASS_ADAPTER_BASELINE", input_identity_preserved=True)
        finally:
            container.store.engine.dispose()
    except Exception as exc:
        report.update(status="FAIL", error_type=type(exc).__name__, error_code=getattr(exc, "code", None))
        raise
    finally:
        monitor.stopped.set()
        atomic_report(output, report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=("wd", "pixai"), required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    run(args.model, args.manifest, args.output_dir)
