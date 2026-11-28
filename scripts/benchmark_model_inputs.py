"""P5 isolated CPU-input benchmark: synthetic inputs, no real weights or user library.

Run from the repo root in the validated model environment:
    python -m scripts.benchmark_model_inputs
No concurrent performance jobs. These are single-call resource samples, not p95
or a model-quality measurement; no forced GC or claim of a cold OS disk cache.
"""

import argparse
import hashlib
import json
import os
import platform
import random
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/reports/Model-Input-P5-Performance.json"
COLD_BUDGET = 2 * 1024**3
HIT_BUDGET = 256 * 1024**2
INTERVAL = 0.01
TIMEOUT = 600
FAMILIES = ("wd", "pixai")
SAMPLES = ("regular", "maximum")
MODES = ("baseline", "miss", "hit")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fingerprints():
    names = [
        "scripts/benchmark_model_inputs.py",
        "tests/model_input_reference.py",
        "tests/test_model_input_equivalence.py",
        "pvi_core/vision/adapters/input_cache.py",
        "pvi_core/vision/adapters/onnx_tagger.py",
        "pvi_core/vision/adapters/pixai_tagger.py",
        "pvi_core/kernel/model_inputs.py",
        "pvi_core/platform/config.py",
        "pvi_core/platform/file_safety.py",
        "pvi_core/vision/tagging.py",
        "docs/plans/Model_Input_Cache_P5_Executable_Spec.md",
    ]
    return {name: digest(ROOT / name) for name in names}


def safe_root(root):
    root = root.resolve()
    assert root.parent == Path(tempfile.gettempdir()).resolve()
    assert root.name.startswith("pvi-model-input-p5-")
    assert json.loads((root / "synthetic-only.json").read_text())["synthetic_only"] is True
    return root


def image_name(family, sample):
    return f"{family}-{sample}"


def seed(root, family, sample):
    from PIL import Image

    shape = (2048, 1536) if sample == "regular" else ((6324, 6324) if family == "wd" else (8000, 5000))
    noise = Image.frombytes("L", shape, random.Random(20261103).randbytes(shape[0] * shape[1])).point(
        lambda x: (x // 16) * 17
    )
    image = Image.merge(
        "RGBA",
        (
            noise,
            noise.point(lambda x: (x * 3) % 256),
            noise.point(lambda x: 255 - x),
            noise.point(lambda x: 64 + x * 191 // 255),
        ),
    )
    path = root / (image_name(family, sample) + ".png")
    image.save(path, format="PNG")
    image.close()
    noise.close()
    assert path.stat().st_size <= 100 * 1024**2
    meta = {
        "width": shape[0],
        "height": shape[1],
        "pixels": shape[0] * shape[1],
        "bytes": path.stat().st_size,
        "sha256": digest(path),
        "generator": "seed20261103 16-level correlated RGBA texture; alpha64..255",
    }
    (root / (image_name(family, sample) + ".source.json")).write_text(json.dumps(meta), encoding="utf-8")


def dependencies(family):
    import numpy as np

    sys.path.insert(0, str(ROOT / "tests"))
    from test_model_input_equivalence import preprocessing_manifest

    from pvi_core.vision.adapters.input_cache import ModelInputCache

    if family == "pixai":
        import torch
        import torchvision  # noqa: F401
        from model_input_reference import pixai_reference

        from pvi_core.vision.adapters.pixai_tagger import preprocess_image

        torch.set_num_threads(4)
        manifest = preprocessing_manifest("pixai-local-v1")

        def produce(raw):
            return preprocess_image(raw, 1008).numpy()

        def reference(raw):
            return pixai_reference(raw, 1008).numpy()
    else:
        import onnxruntime  # noqa: F401
        from model_input_reference import wd_reference

        from pvi_core.vision.adapters.onnx_tagger import preprocess_image

        manifest = preprocessing_manifest("onnx-tagger-v1")

        def produce(raw):
            return preprocess_image(raw, manifest["preprocess"])

        def reference(raw):
            return wd_reference(raw, manifest["preprocess"])

    return np, ModelInputCache, manifest, produce, reference


def prime(root, family, sample):
    np, cache_type, m, produce, reference = dependencies(family)
    name = image_name(family, sample)
    raw = (root / (name + ".png")).read_bytes()
    expected = reference(raw)
    expected_bytes = np.ascontiguousarray(expected, dtype="<f4").tobytes()
    cache = cache_type(root / (name + "-primed"), enabled=True)
    actual, evidence = cache.get_or_prepare(raw, m, lambda: produce(raw))
    assert actual.shape == expected.shape and actual.tobytes(order="C") == expected_bytes
    (root / (name + ".expected.json")).write_text(
        json.dumps(
            {
                "input_sha256": hashlib.sha256(expected_bytes).hexdigest(),
                "shape": list(actual.shape),
                "dtype": actual.dtype.str,
                "evidence": evidence,
            }
        ),
        encoding="utf-8",
    )


def worker(root, family, sample, mode):
    np, cache_type, m, produce, _ = dependencies(family)
    name = image_name(family, sample)
    target = root / (name + "-" + mode)
    target.mkdir()
    cache = cache_type(root / (name + "-primed") if mode == "hit" else target / "data", enabled=True)
    source = json.loads((root / (name + ".source.json")).read_text())
    expected = json.loads((root / (name + ".expected.json")).read_text())
    (target / "ready.json").write_text(
        json.dumps({"pid": os.getpid(), "runtime_versions": m["runtime_versions"]})
    )
    deadline = time.monotonic() + TIMEOUT
    while not (target / "go").exists():
        if time.monotonic() > deadline:
            raise TimeoutError("measurement barrier")
        time.sleep(INTERVAL)
    calls = 0

    def producer(raw):
        nonlocal calls
        calls += 1
        assert mode != "hit", "hit unexpectedly called preprocessing"
        return produce(raw)

    started = time.perf_counter()
    raw = (root / (name + ".png")).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == source["sha256"]
    evidence = None
    if mode == "baseline":
        value = producer(raw)
    else:
        value, evidence = cache.get_or_prepare(raw, m, lambda: producer(raw))
    assert value.dtype == np.dtype("<f4")
    canonical = np.ascontiguousarray(value, dtype="<f4")
    input_hash = hashlib.sha256(canonical.tobytes()).hexdigest()
    assert list(value.shape) == expected["shape"] and input_hash == expected["input_sha256"]
    if evidence is not None:
        assert evidence == expected["evidence"]
    assert calls == (0 if mode == "hit" else 1)
    result = {
        "source": source,
        "input_sha256": input_hash,
        "shape": list(value.shape),
        "dtype": value.dtype.str,
        "input_evidence": evidence,
        "producer_calls": calls,
        "elapsed_ms": (time.perf_counter() - started) * 1000,
        "exact_reference": True,
    }
    (target / "result.json").write_text(json.dumps(result), encoding="utf-8")


def command(root, role, family, sample, mode=None):
    args = [
        sys.executable,
        "-m",
        "scripts.benchmark_model_inputs",
        "--role",
        role,
        "--root",
        str(root),
        "--family",
        family,
        "--sample",
        sample,
    ]
    if mode:
        args += ["--mode", mode]
    return args


def measure(root, family, sample, mode):
    name = image_name(family, sample)
    target = root / (name + "-" + mode)
    log = root / (name + "-" + mode + ".log")
    with log.open("w", encoding="utf-8") as output:
        child = subprocess.Popen(
            command(root, "worker", family, sample, mode),
            cwd=ROOT,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        deadline = time.monotonic() + TIMEOUT
        samples = []
        try:
            while not (target / "ready.json").exists():
                if child.poll() is not None:
                    raise RuntimeError(f"worker exited before ready: {log}")
                if time.monotonic() > deadline:
                    raise TimeoutError("worker imports")
                time.sleep(INTERVAL)
            ready = json.loads((target / "ready.json").read_text())
            process = psutil.Process(ready["pid"])
            assert process.pid == child.pid or child.pid in [p.pid for p in process.parents()]
            before = process.memory_info()
            baseline = before.rss
            began = time.perf_counter()
            (target / "go").write_text("start", encoding="ascii")
            while child.poll() is None:
                try:
                    info = process.memory_info()
                    samples.append(
                        {
                            "ms": (time.perf_counter() - began) * 1000,
                            "rss": info.rss,
                            "lifetime_peak": getattr(info, "peak_wset", None),
                        }
                    )
                except psutil.NoSuchProcess:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError("worker operation")
                time.sleep(INTERVAL)
            child.wait()
            assert child.returncode == 0, f"worker failed: {log}"
            assert samples
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    result = json.loads((target / "result.json").read_text())
    peak = max(max(s["rss"], s["lifetime_peak"] or 0) for s in samples)
    delta = max(0, peak - baseline)
    budget = HIT_BUDGET if mode == "hit" else COLD_BUDGET
    return result | {
        "family": family,
        "sample": sample,
        "mode": mode,
        "baseline_rss": baseline,
        "baseline_lifetime_peak": getattr(before, "peak_wset", None),
        "peak_rss": peak,
        "peak_increment_bytes": delta,
        "budget_bytes": budget,
        "samples": samples,
        "launcher_pid": child.pid,
        "measured_worker_pid": ready["pid"],
        "runtime_versions": ready["runtime_versions"],
        "passed": delta <= budget and result["exact_reference"],
        "log": str(log),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=["seed", "prime", "worker"])
    parser.add_argument("--root", type=Path)
    parser.add_argument("--family", choices=FAMILIES)
    parser.add_argument("--sample", choices=SAMPLES)
    parser.add_argument("--mode", choices=MODES)
    args = parser.parse_args()
    if args.role:
        root = safe_root(args.root)
        if args.role == "seed":
            seed(root, args.family, args.sample)
        elif args.role == "prime":
            prime(root, args.family, args.sample)
        else:
            worker(root, args.family, args.sample, args.mode)
        return
    source = fingerprints()
    root = Path(tempfile.mkdtemp(prefix="pvi-model-input-p5-"))
    (root / "synthetic-only.json").write_text(json.dumps({"synthetic_only": True}))
    report = {
        "date": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "source_fingerprints": source,
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "platform": platform.platform(),
        "python": sys.version,
        "sample_interval_seconds": INTERVAL,
        "scope": "Synthetic CPU preprocessing only, no real weights, GPU/model inference, real user library or quality claim.",
        "baseline": "Dependencies loaded; before source raw read/hash, tensor computation/cache read and verification.",
        "sampling": "10ms RSS plus Windows lifetime peak conservatively included; import peaks can overestimate measured delta.",
        "os_cache_cleared": False,
        "forced_gc": False,
        "cold_budget_bytes": COLD_BUDGET,
        "hit_budget_bytes": HIT_BUDGET,
        "output_cache_priority": "Full prediction outputs are reused before this path; that optimization is not timed here.",
        "temporary_root": str(root),
        "cases": [],
        "status": "RUNNING",
    }

    def save():
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    save()
    try:
        for family in FAMILIES:
            for sample in SAMPLES:
                for role in ("seed", "prime"):
                    subprocess.run(command(root, role, family, sample), cwd=ROOT, check=True, timeout=TIMEOUT)
                for mode in MODES:
                    value = measure(root, family, sample, mode)
                    report["cases"].append(value)
                    save()
                    print(
                        json.dumps(
                            {
                                k: value[k]
                                for k in (
                                    "family",
                                    "sample",
                                    "mode",
                                    "peak_increment_bytes",
                                    "elapsed_ms",
                                    "producer_calls",
                                    "passed",
                                )
                            }
                        ),
                        flush=True,
                    )
                assert (
                    digest(root / (image_name(family, sample) + ".png"))
                    == report["cases"][-1]["source"]["sha256"]
                )
        report["source_unchanged"] = source == fingerprints()
        report["status"] = (
            "PASS_CPU_INPUT_SCOPE"
            if report["source_unchanged"] and all(c["passed"] for c in report["cases"])
            else "FAIL_CPU_INPUT_GATE"
        )
    except BaseException as exc:
        report["status"] = "INCOMPLETE"
        report["error"] = str(exc)
        save()
        raise
    save()
    if report["status"] != "PASS_CPU_INPUT_SCOPE":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
