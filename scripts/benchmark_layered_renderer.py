"""Frozen P4 renderer RSS probe. Generated 40MP inputs only; no models or real library.

Run from repository root with the validated Python environment:
  python -m scripts.benchmark_layered_renderer
Seeds are generated in separate processes. Each measured process imports the real
renderer, announces readiness before reading/decoding its PNG, then generates one
rendition. Parent samples RSS and records OS lifetime high-water as a conservative
supplement. No forced GC and no claimed OS-cache-cold measurement.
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

REPO = Path(__file__).resolve().parents[1]
BUDGET = 1024**3
WIDTH, HEIGHT = 8000, 5000
INTERVAL = 0.01
TIMEOUT = 600


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def fingerprints():
    paths = [
        Path(__file__),
        REPO / "pvi_core/assets/adapters/renditions.py",
        REPO / "pvi_core/assets/adapters/files.py",
        REPO / "pvi_core/assets/adapters/scope_files.py",
        REPO / "pvi_core/platform/config.py",
    ]
    return {p.resolve().relative_to(REPO).as_posix(): digest(p) for p in paths}


def checked_root(root):
    root = root.resolve()
    assert root.parent == Path(tempfile.gettempdir()).resolve()
    assert root.name.startswith("pvi-layered-renderer-")
    assert json.loads((root / "synthetic-only.json").read_text())["synthetic_only"] is True
    return root


def seed(root, mode):
    from PIL import Image, ImageCms

    # Deterministic high-detail correlated RGB texture, bounded below the 100MiB input limit.
    noise = Image.frombytes("L", (WIDTH, HEIGHT), random.Random(731).randbytes(WIDTH * HEIGHT)).point(
        lambda x: (x // 16) * 17
    )
    image = Image.merge("RGB", (noise, noise.point(lambda x: (x * 3) % 256), noise.point(lambda x: 255 - x)))
    if mode.startswith("alpha"):
        image.putalpha(noise.point(lambda x: 64 + x * 191 // 255))
    if mode == "alpha_icc":
        image.info["icc_profile"] = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    path = root / (mode + ".png")
    image.save(path, format="PNG")
    assert path.stat().st_size <= 100 * 1024**2, "fixture exceeds production input-byte support"
    (root / (mode + "-source.json")).write_text(
        json.dumps(
            {
                "mode": mode,
                "width": WIDTH,
                "height": HEIGHT,
                "pixels": WIDTH * HEIGHT,
                "bytes": path.stat().st_size,
                "sha256": digest(path),
                "generator": "seed731 16-level grayscale noise with deterministic RGB channel transforms; alpha64..255",
            }
        ),
        encoding="utf-8",
    )


def worker(root, mode, name):
    from PIL import __version__ as pillow_version

    from pvi_core.assets.adapters.renditions import RenditionFiles, recipe
    from pvi_core.platform.config import ImagesConfig

    target = root / f"{mode}-{name}"
    target.mkdir()
    renderer = RenditionFiles(target, ImagesConfig())
    before = json.loads((root / (mode + "-source.json")).read_text())
    # All production imports completed; source PNG has not been opened by this process.
    (target / "ready.json").write_text(
        json.dumps({"pid": os.getpid(), "recipe": recipe(name), "pillow": pillow_version})
    )
    deadline = time.monotonic() + TIMEOUT
    while not (target / "go").exists():
        if time.monotonic() > deadline:
            raise TimeoutError("parent did not release measurement barrier")
        time.sleep(INTERVAL)
    started = time.perf_counter()
    raw = (root / (mode + ".png")).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == before["sha256"]
    result = renderer.generate(raw, before["sha256"], name)
    # Actual byte and image-format verification remains inside the measured interval.
    output, verified = renderer.read(before["sha256"], name)
    assert result == verified and hashlib.sha256(output).hexdigest() == result["content_hash"]
    report = {
        "source": before,
        "source_unchanged": digest(root / (mode + ".png")) == before["sha256"],
        "output": result,
        "elapsed_ms": (time.perf_counter() - started) * 1000,
        "cache_bytes": sum(p.stat().st_size for p in renderer.root.iterdir() if p.is_file()),
    }
    (target / "result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def command(root, role, mode, recipe=None):
    args = [
        sys.executable,
        "-m",
        "scripts.benchmark_layered_renderer",
        "--role",
        role,
        "--root",
        str(root),
        "--mode",
        mode,
    ]
    if recipe:
        args += ["--recipe", recipe]
    return args


def measure(root, mode, name):
    target = root / f"{mode}-{name}"
    log = root / f"{mode}-{name}.log"
    with log.open("w", encoding="utf-8") as output:
        child = subprocess.Popen(
            command(root, "worker", mode, name), cwd=REPO, stdout=output, stderr=subprocess.STDOUT
        )
        process = psutil.Process(child.pid)
        deadline = time.monotonic() + TIMEOUT
        samples = []
        try:
            while not (target / "ready.json").exists():
                if child.poll() is not None:
                    raise RuntimeError(f"worker exited before ready: {log}")
                if time.monotonic() > deadline:
                    raise TimeoutError("renderer imports timeout")
                time.sleep(INTERVAL)
            ready_process = json.loads((target / "ready.json").read_text())
            measured = psutil.Process(ready_process["pid"])
            assert measured.pid == child.pid or child.pid in [parent.pid for parent in measured.parents()]
            process = measured
            baseline = process.memory_info().rss
            start = time.perf_counter()
            (target / "go").write_text("start", encoding="ascii")
            while child.poll() is None:
                try:
                    info = process.memory_info()
                    samples.append(
                        {
                            "elapsed_ms": (time.perf_counter() - start) * 1000,
                            "rss": info.rss,
                            "lifetime_peak_rss": getattr(info, "peak_wset", None),
                        }
                    )
                except psutil.NoSuchProcess:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError("renderer generation timeout")
                time.sleep(INTERVAL)
            child.wait()
            assert child.returncode == 0, f"worker failed: {log}"
            assert samples, "no measured samples"
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    result = json.loads((target / "result.json").read_text())
    ready = json.loads((target / "ready.json").read_text())
    peak = max(max(s["rss"], s["lifetime_peak_rss"] or 0) for s in samples)
    delta = max(0, peak - baseline)
    return {
        **result,
        "case": f"{mode}-{name}",
        "recipe": ready["recipe"],
        "baseline_rss": baseline,
        "measured_worker_pid": ready["pid"],
        "launcher_pid": child.pid,
        "peak_rss": peak,
        "peak_increment_bytes": delta,
        "budget_bytes": BUDGET,
        "sample_interval_seconds": INTERVAL,
        "samples": samples,
        "passed": delta <= BUDGET and result["source_unchanged"],
        "log": str(log),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=["seed", "worker"])
    parser.add_argument("--root", type=Path)
    parser.add_argument("--mode", choices=["opaque", "alpha", "alpha_icc"])
    parser.add_argument("--recipe", choices=["fit1600", "fit2560"])
    args = parser.parse_args()
    if args.role:
        root = checked_root(args.root)
        assert args.mode
        if args.role == "seed":
            seed(root, args.mode)
        else:
            assert args.recipe
            worker(root, args.mode, args.recipe)
        return
    source = fingerprints()
    root = Path(tempfile.mkdtemp(prefix="pvi-layered-renderer-"))
    (root / "synthetic-only.json").write_text(json.dumps({"synthetic_only": True}))
    cases = []
    for mode in ("opaque", "alpha", "alpha_icc"):
        subprocess.run(command(root, "seed", mode), cwd=REPO, check=True, timeout=TIMEOUT)
        for name in ("fit1600", "fit2560"):
            cases.append(measure(root, mode, name))
            print(
                json.dumps(
                    {
                        "case": cases[-1]["case"],
                        "peak_increment_bytes": cases[-1]["peak_increment_bytes"],
                        "passed": cases[-1]["passed"],
                    }
                ),
                flush=True,
            )
    unchanged = source == fingerprints()
    report = {
        "date": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "synthetic_only": True,
        "scope": "40MP generated PNG; real sequential renderer; no models, real library, forced GC or OS cache reset",
        "baseline": "worker imports complete, before reading or decoding source; seeds in separate processes",
        "measurement": "10ms RSS samples plus Windows lifetime peak_wset conservatively included; short spikes may be missed without OS peak counter; not p95",
        "python": sys.version,
        "platform": platform.platform(),
        "psutil": psutil.__version__,
        "temporary_root": str(root),
        "cases": cases,
        "source_fingerprints": source,
        "source_unchanged": unchanged,
        "passed": unchanged and all(c["passed"] for c in cases),
    }
    destination = REPO / "docs/reports/Layered-P4-Renderer-RSS.json"
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not report["passed"]:
        raise SystemExit("Renderer RSS budget failed; see report")


if __name__ == "__main__":
    main()
