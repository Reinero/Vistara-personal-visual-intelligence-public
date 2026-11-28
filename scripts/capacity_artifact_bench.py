"""Read-only input benchmark for PVI tag-predictions. Requires Python 3.14+ and psutil."""

import argparse
import hashlib
import json
import math
import os
import platform
import random
import subprocess
import tempfile
import threading
import time
from contextlib import nullcontext
from pathlib import Path

import psutil
from compression import zstd


def quantiles(values):
    ordered = sorted(values)
    return {
        key: round(ordered[math.ceil(len(ordered) * p) - 1], 5)
        for key, p in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))
    }


def gpu_reading():
    value = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,memory.used", "--format=csv,noheader,nounits"],
        text=True,
        timeout=3,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return {name.strip(): int(used) for name, used in (line.rsplit(",", 1) for line in value.splitlines())}


def observe(stop, proc, report):
    while not stop.is_set():
        report["peak_rss_bytes"] = max(report["peak_rss_bytes"], proc.memory_info().rss)
        report["min_host_available_bytes"] = min(
            report["min_host_available_bytes"], psutil.virtual_memory().available
        )
        report["samples"] += 1
        try:
            for name, used in gpu_reading().items():
                report["whole_device_peak_mib"][name] = max(
                    used, report["whole_device_peak_mib"].get(name, 0)
                )
        except (OSError, ValueError, subprocess.SubprocessError):
            report["gpu_read_failures"] += 1
        stop.wait(1)


def run(data, temp_parent, iterations, seed, level):
    paths = sorted((data / "tag-predictions").glob("*.json"))
    if not paths:
        raise ValueError("No prediction JSON artifacts")
    proc = psutil.Process()
    resources = dict(
        peak_rss_bytes=0,
        min_host_available_bytes=psutil.virtual_memory().available,
        whole_device_peak_mib={},
        samples=0,
        gpu_read_failures=0,
    )
    stop = threading.Event()
    sampler = threading.Thread(target=observe, args=(stop, proc, resources))
    sampler.start()
    cpu_before = proc.cpu_times()
    wall = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix="pvi-frame-bench-", dir=temp_parent) as temporary:
            pack = Path(temporary) / "sample.pack"
            offsets, raw_lengths, encode_ms, decode_ms = [], [], [], []
            with pack.open("xb") as dst:
                for path in paths:
                    raw = path.read_bytes()
                    t = time.perf_counter_ns()
                    frame = zstd.compress(raw, level=level)
                    u = time.perf_counter_ns()
                    restored = zstd.decompress(frame)
                    v = time.perf_counter_ns()
                    if restored != raw or hashlib.sha256(raw).hexdigest() != path.stem:
                        raise ValueError("Artifact failed digest or byte-level round trip")
                    encode_ms.append((u - t) / 1e6)
                    decode_ms.append((v - u) / 1e6)
                    offsets.append((dst.tell(), len(frame)))
                    raw_lengths.append(len(raw))
                    dst.write(frame)
                dst.flush()
                os.fsync(dst.fileno())
            packed_length = pack.stat().st_size
            random_reads = {}
            for batch in (1, min(32, len(paths))):
                generator = random.Random(seed + batch)
                workloads = [generator.sample(range(len(paths)), batch) for _ in range(iterations)]
                for kind in ("original-files", "packed-frames"):
                    elapsed = []
                    with pack.open("rb") if kind == "packed-frames" else nullcontext(None) as source:
                        for indices in workloads:
                            t = time.perf_counter_ns()
                            for i in indices:
                                if source is None:
                                    raw = paths[i].read_bytes()
                                else:
                                    offset, length = offsets[i]
                                    source.seek(offset)
                                    raw = zstd.decompress(source.read(length))
                                if (
                                    len(raw) != raw_lengths[i]
                                    or hashlib.sha256(raw).hexdigest() != paths[i].stem
                                ):
                                    raise ValueError("Random read failed digest or length validation")
                            elapsed.append((time.perf_counter_ns() - t) / 1e6)
                    random_reads[f"{kind}/batch-{batch}"] = {"ms": quantiles(elapsed), "samples_ms": elapsed}
    finally:
        stop.set()
        sampler.join()
    after = proc.cpu_times()
    resources.update(
        process_cpu_seconds=after.user + after.system - cpu_before.user - cpu_before.system,
        wall_seconds=time.perf_counter() - wall,
        scratch_peak_payload_bytes=packed_length,
    )
    return {
        "environment": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "psutil": psutil.__version__,
            "zstd": zstd.zstd_version,
            "hardware_threads": psutil.cpu_count(),
            "host_ram_bytes": psutil.virtual_memory().total,
        },
        "protocol": {
            "seed": seed,
            "iterations": iterations,
            "zstd_level": level,
            "cache": "not flushed; warm",
            "read": "files versus per-artifact frames in one ephemeral pack; offsets in RAM; includes sha256, excludes JSON parsing",
        },
        "count": len(paths),
        "raw_bytes": sum(raw_lengths),
        "zstd_payload_bytes": packed_length,
        "logical_sha_list_digest": hashlib.sha256("".join(path.stem for path in paths).encode()).hexdigest(),
        "round_trips_verified": len(paths),
        "encode_ms": quantiles(encode_ms),
        "decode_ms": quantiles(decode_ms),
        "random_read": random_reads,
        "resources": resources,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument(
        "--output", required=True, type=Path, help="New aggregate JSON containing no asset paths or scores"
    )
    parser.add_argument(
        "--temp-parent", type=Path, help="Directory on test storage for temporary compressed pack"
    )
    parser.add_argument("--iterations", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20261126)
    parser.add_argument("--level", type=int, default=3)
    args = parser.parse_args()
    if (
        args.iterations < 1
        or args.output.exists()
        or args.output.resolve().is_relative_to(args.data.resolve())
    ):
        parser.error("Use positive iterations and a new output outside the input data directory")
    if args.temp_parent and args.temp_parent.resolve().is_relative_to(args.data.resolve()):
        parser.error("Place temporary storage outside the input data directory")
    result = run(args.data, args.temp_parent, args.iterations, args.seed, args.level)
    with args.output.open("x", encoding="utf8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")
    print(
        json.dumps(
            {key: result[key] for key in ("count", "raw_bytes", "zstd_payload_bytes", "round_trips_verified")}
        )
    )
