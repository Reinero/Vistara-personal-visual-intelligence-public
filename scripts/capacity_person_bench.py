"""Read-only CPU character candidate benchmark. Emits aggregate JSON, never IDs, vectors or paths.

Pilot: python -m scripts.capacity_person_bench --trial D:/PVI-Trials/character-blind-20261125
Export: --vectors features.npy (or NPZ with --key features); optional authoritative --distances gold.npy
Install numpy in the benchmark environment. faiss-cpu, onnxruntime are optional and reported.
--metric-model with the pinned CCIP weights validates the scalar distance on a sampled submatrix.
Use separate processes per backend to attribute process peak RSS and account for build memory.
"""

import argparse
import ctypes
import hashlib
import json
import math
import os
import platform
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import numpy as np

METRIC_SHA = "7e4646fdfbe369ad485b227ec47ac4092c98b8deef3af44e19fdbd8ba7bc25c1"


def checksum(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def peak_rss():
    if sys.platform == "win32":
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                (key, ctypes.c_size_t)
                for key in (
                    "peak_ws",
                    "ws",
                    "peak_pool",
                    "pool",
                    "peak_nonpool",
                    "nonpool",
                    "pagefile",
                    "peak_pagefile",
                )
            ]

        counters = Counters()
        counters.size = ctypes.sizeof(counters)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        fn = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        if fn(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.size):
            return counters.peak_ws
        return None
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak if sys.platform == "darwin" else peak * 1024)


def percentiles(values):
    if not values:
        return None
    return {f"p{q}": float(np.percentile(values, q)) for q in (50, 95, 99)}


def units(values):
    arr = np.asarray(values, dtype=np.float32, order="C")
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    if not np.all(np.isfinite(norms) & (norms > 0)):
        raise ValueError("Vectors contain non-finite values or zero norms")
    return np.ascontiguousarray(arr / norms)


def metric(ip):
    return np.clip((29.18642234802246 - 29.186418533325195 * ip) / 58.37284469604492, 0, 1)


def vectors_from(path, key, allowance):
    if path.suffix.lower() == ".npz":
        with zipfile.ZipFile(path) as archive:
            if archive.getinfo(key + ".npy").file_size > allowance / 2:
                raise ValueError("Compressed input exceeds memory budget; use memory-mapped NPY")
        with np.load(path, allow_pickle=False) as archive:
            return archive[key]
    return np.load(path, mmap_mode="r", allow_pickle=False)


def validate_metric(path, vectors, ids, gold, threshold):
    if not path:
        return {"status": "NOT_RUN_NO_MODEL"}
    if checksum(path) != METRIC_SHA:
        raise ValueError("Unknown CCIP metric; pin and validate its formula separately")
    try:
        import onnxruntime as ort
    except ImportError:
        return {"status": "NOT_RUN_NO_ONNXRUNTIME"}
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 4
    session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
    x = np.asarray(vectors[ids], dtype=np.float32)
    native = session.run(None, {"input": x})[0]
    formula = metric(units(x) @ units(x).T)
    if native.shape != formula.shape or not np.all(np.isfinite(native)):
        raise ValueError("Unexpected native metric output")
    delta = float(np.abs(native - formula).max())
    # Exclude self-pairs from edge comparisons. Diagonal may contain tiny roundoff.
    mask = ~np.eye(len(ids), dtype=bool)
    flips = int(np.count_nonzero(((native <= threshold) != (formula <= threshold)) & mask))
    archived_error = float(np.abs(native - gold[np.ix_(ids, ids)]).max()) if gold is not None else None
    return dict(
        status="MATCH_ON_SAMPLE"
        if delta <= 1e-5 and flips == 0 and (archived_error is None or archived_error <= 1e-5)
        else "METRIC_MISMATCH",
        sample=len(ids),
        model_sha256=METRIC_SHA,
        max_abs_error=delta,
        archive_max_abs_error=archived_error,
        directed_threshold_flips=flips,
    )


def build_index(method, vectors, rng, opts, faiss):
    n, dim = vectors.shape
    if method == "hnsw":
        idx = faiss.IndexHNSWFlat(dim, opts.m, faiss.METRIC_INNER_PRODUCT)
        idx.hnsw.efConstruction = opts.ef_build
        idx.hnsw.efSearch = max(opts.ef_search, min(n, opts.candidates + 1))
    elif method == "flat":
        idx = faiss.IndexFlatIP(dim)
    else:
        # 39 training examples/centroid is the conservative FAISS default warning threshold.
        train_n = min(n, opts.train)
        required = 39 * max(opts.nlist, 256 if method == "ivfpq" else 1)
        if train_n < required:
            return None, {"status": "NOT_RUN_SMALL_TRAIN_SET", "available": train_n, "required": required}
        coarse = faiss.IndexFlatIP(dim)
        if method == "ivfpq":
            idx = faiss.IndexIVFPQ(coarse, dim, opts.nlist, opts.pq_m, 8, faiss.METRIC_INNER_PRODUCT)
            idx.pq.cp.seed = opts.seed
        else:
            idx = faiss.IndexIVFFlat(coarse, dim, opts.nlist, faiss.METRIC_INNER_PRODUCT)
        idx.cp.seed = opts.seed
        train_ids = rng.choice(n, train_n, replace=False)
        idx.train(units(vectors[train_ids]))
        idx.nprobe = min(opts.nprobe, opts.nlist)
    for start in range(0, n, opts.block):
        idx.add(units(vectors[start : start + opts.block]))
    return idx, {}


def benchmark(args):
    start_wall, start_cpu = time.perf_counter(), time.process_time()
    rng = np.random.default_rng(args.seed)
    path = args.vectors
    if args.trial:
        path = args.trial / "rev2/features-ccip/features.npy"
        args.distances = args.trial / "ccip/distances.npy"
        args.metric_model = args.trial / "weights/ccip_onnx/model_metrics.onnx"
    ram_budget = args.max_gib * 2**30
    vectors = vectors_from(path, args.key, ram_budget)
    if vectors.ndim != 2 or vectors.shape[0] < 2 or vectors.shape[1] != 768 or vectors.dtype != np.float32:
        raise ValueError("Expected at least two 768-dimensional float32 CCIP vectors")
    n, dim = vectors.shape
    gold = np.load(args.distances, mmap_mode="r", allow_pickle=False) if args.distances else None
    if gold is not None and gold.shape != (n, n):
        raise ValueError("Gold matrix must match vector order and dimension")
    candidates, k = min(n - 1, args.candidates), min(n - 1, args.k)
    if k > candidates:
        raise ValueError("Candidate pool must cover requested top-k")
    queries = rng.choice(n, min(n, args.queries), replace=False)
    checks = validate_metric(args.metric_model, vectors, queries[:128], gold, args.threshold)
    if checks["status"] == "METRIC_MISMATCH":
        raise ValueError("Pinned metric or declared vector order disagrees on sampled pairs")
    info = dict(
        schema=1,
        hardware=dict(platform=platform.system(), arch=platform.machine(), logical_cpus=os.cpu_count()),
        python=platform.python_version(),
        numpy=np.__version__,
        method=args.method,
        n=n,
        dim=dim,
        query_count=len(queries),
        seed=args.seed,
        top_k=k,
        candidates=candidates,
        block=args.block,
        threshold=args.threshold,
        metric_validation=checks,
        inputs={
            "vectors_sha256": checksum(path),
            "vector_file_bytes": path.stat().st_size,
            "gold_source": "frozen native distances in identical row order"
            if gold is not None
            else "full-scan pinned formula; sampled ONNX verification status above",
            "gold_sha256": checksum(args.distances) if gold is not None else None,
        },
        cpu_threads=args.threads,
        gpu="CPU_ONLY",
        gpu_process_allocated_bytes=0,
        shared_gpu_peak_bytes=None,
        shared_gpu_monitor="NOT_MEASURED; pair with external sampler",
        parameters=dict(
            m=args.m,
            ef_search_requested=args.ef_search,
            ef_build=args.ef_build,
            nlist=args.nlist,
            nprobe=args.nprobe,
            pq_m=args.pq_m,
            train=args.train,
        ),
    )
    idx = None
    if args.method != "reference":
        try:
            import faiss
        except ImportError:
            return info | {"status": "NOT_RUN_NO_FAISS", "peak_rss_bytes": peak_rss()}
        info["faiss"] = str(faiss.__version__)
        idx_memory = n * (
            96 + 8
            if args.method == "ivfpq" and args.pq_m == 96
            else (args.pq_m + 8 if args.method == "ivfpq" else dim * 4 + 8)
        )
        if args.method == "hnsw":
            idx_memory += n * (args.m * 12 + 64)
        if args.method.startswith("ivf"):
            idx_memory += 2 * min(n, args.train) * dim * 4
        approx = idx_memory + min(n, args.block) * dim * 16 + (peak_rss() or 0)
        if approx > ram_budget:
            return info | {"status": "NOT_RUN_ESTIMATED_MEMORY", "estimated_bytes": approx}
        faiss.omp_set_num_threads(args.threads)
        when = time.perf_counter()
        idx, skipped = build_index(args.method, vectors, rng, args, faiss)
        if idx is None:
            return info | skipped
        info["build_seconds"] = time.perf_counter() - when
        if args.method == "hnsw":
            info["parameters"]["ef_search_effective"] = idx.hnsw.efSearch
        if args.measure_io:
            with tempfile.TemporaryDirectory(prefix="pvi-capacity-faiss-", dir=args.index_temp_parent) as folder:
                target = str(Path(folder) / "index.bin")
                faiss.write_index(idx, target)
                info["index_file_bytes"] = os.path.getsize(target)
                del idx
                when = time.perf_counter()
                idx = faiss.read_index(target)
                info["reload_seconds_warm_fs"] = time.perf_counter() - when
    raw_samples = []
    for query in queries:
        when = time.perf_counter()
        u = units(vectors[query : query + 1])
        dist = np.empty(n, np.float32)
        for i in range(0, n, args.block):
            count = min(args.block, n - i)
            if gold is not None:
                dist[i : i + count] = gold[query, i : i + count]
            else:
                dist[i : i + count] = metric(units(vectors[i : i + count]) @ u[0])
        if not np.isfinite(dist).all():
            raise ValueError("Gold distances contain non-finite values")
        dist[query] = np.inf
        ordered = np.argsort(dist, kind="stable")[:k]
        true_degree = int((dist <= args.threshold).sum())
        oracle_ms = (time.perf_counter() - when) * 1000
        when = time.perf_counter()
        if idx is None:
            scores = np.empty(n, np.float32)
            for i in range(0, n, args.block):
                batch = units(vectors[i : i + args.block])
                scores[i : i + len(batch)] = batch @ u[0]
            scores[query] = -np.inf
            retrieved = np.argsort(-scores, kind="stable")[:candidates]
        else:
            found = idx.search(u, candidates + 1)[1][0]
            retrieved = found[(found >= 0) & (found != query)][:candidates]
        search_ms = (time.perf_counter() - when) * 1000
        when = time.perf_counter()
        # Simulate random gathers from original vectors, NOT precomputed gold lookup for latency.
        refined = metric(units(vectors[retrieved]) @ u[0])
        ranked = retrieved[np.lexsort((retrieved, refined))[:k]]
        accepted = retrieved[refined <= args.threshold]
        rerank_ms = (time.perf_counter() - when) * 1000
        tp = int((dist[accepted] <= args.threshold).sum())
        raw_samples.append(
            dict(
                search_ms=search_ms,
                rerank_ms=rerank_ms,
                combined_ms=search_ms + rerank_ms,
                oracle_ms=oracle_ms,
                neighbor_hits=len(set(ranked) & set(ordered)),
                threshold_true=true_degree,
                threshold_tp=tp,
                threshold_fp=len(accepted) - tp,
            )
        )
    total_true = sum(r["threshold_true"] for r in raw_samples)
    total_tp = sum(r["threshold_tp"] for r in raw_samples)
    wall = time.perf_counter() - start_wall
    return info | dict(
        status="MEASURED",
        latency_ms={
            key: percentiles([r[key] for r in raw_samples])
            for key in ["search_ms", "rerank_ms", "combined_ms", "oracle_ms"]
        },
        topk_recall=sum(r["neighbor_hits"] for r in raw_samples) / (k * len(queries)),
        threshold_micro_recall=total_tp / total_true if total_true else None,
        threshold_macro_recall=(
            float(
                np.mean([r["threshold_tp"] / r["threshold_true"] for r in raw_samples if r["threshold_true"]])
            )
            if total_true
            else None
        ),
        empty_gold_queries=sum(r["threshold_true"] == 0 for r in raw_samples),
        saturated_queries=sum(r["threshold_true"] > candidates for r in raw_samples),
        peak_rss_bytes=peak_rss(),
        cpu_seconds=time.process_time() - start_cpu,
        wall_seconds=wall,
        process_cpu_percent=100 * (time.process_time() - start_cpu) / wall,
        index_file_bytes=info.get("index_file_bytes"),
        samples=raw_samples,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--trial", type=Path)
    source.add_argument("--vectors", type=Path)
    parser.add_argument("--key", default="features")
    parser.add_argument("--distances", type=Path)
    parser.add_argument("--metric-model", type=Path)
    parser.add_argument(
        "--method", choices=["reference", "flat", "hnsw", "ivfflat", "ivfpq"], default="reference"
    )
    for name, default in dict(
        queries=64,
        k=10,
        candidates=64,
        block=2048,
        threads=4,
        seed=20261126,
        m=32,
        ef_search=128,
        ef_build=128,
        nlist=256,
        nprobe=16,
        pq_m=96,
        train=100_000,
    ).items():
        parser.add_argument("--" + name.replace("_", "-"), type=int, default=default, dest=name)
    parser.add_argument("--threshold", type=float, default=0.06254200637340546)
    parser.add_argument("--max-gib", type=float, default=12)
    parser.add_argument("--measure-io", action="store_true")
    parser.add_argument("--index-temp-parent", type=Path, help="Volume for the temporary serialized FAISS index")
    args = parser.parse_args()
    if any(x <= 0 for key, x in vars(args).items() if type(x) is int and key != "seed") or args.seed < 0:
        parser.error("Expected positive sizes and nonnegative seed")
    if (
        not 0 <= args.threshold <= 1
        or not math.isfinite(args.max_gib)
        or args.max_gib <= 0
        or 768 % args.pq_m
    ):
        parser.error("Invalid threshold, memory budget or PQ divisor")
    # Apply OpenMP/BLAS budgets at process launch for best reproducibility (numpy is already imported).
    try:
        result = benchmark(args)
    except (OSError, KeyError, ValueError, MemoryError, RuntimeError) as exc:
        print(json.dumps({"status": "FAILED", "error_type": type(exc).__name__}), file=sys.stderr)
        return 2
    print(json.dumps(result, allow_nan=False))
    return 0 if result["status"] == "MEASURED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
