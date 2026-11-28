"""Qualify WD CUDA+CPU against the registered CPU path before production admission."""

import argparse
import hashlib
import json
import statistics
import time
from collections import Counter, defaultdict
from importlib.metadata import distribution, version
from pathlib import Path

import numpy as np

from pvi_core.vision.adapters.onnx_tagger import preprocess_image
from pvi_core.vision.tagging import file_hash, read_labels
from pvi_core.vision.wd_execution import CPU, CUDA, CUDA_OPTIONS
from scripts.b3d_service_sampler import gpu_mib
from scripts.compare_pixai_device_quality import compare_labels
from scripts.compare_pixai_device_quality import statistics as error_statistics
from scripts.probe_pixai_g3 import prepare
from scripts.tagger_probe_support import ProbeMonitor, atomic_report, check


def measure(manifest_path, fixture, out, mode, criteria):
    import onnxruntime as ort

    out.mkdir(parents=True, exist_ok=False)
    report = {"status": "RUNNING", "mode": mode, "peak_rss_bytes": 0}
    result = out / "wd-run.json"
    # The existing CUDA-aware monitor enforces the 12 GiB device hard stop.
    monitor = ProbeMonitor("pixai" if mode == "mixed" else "wd", report, result)
    try:
        report["criteria_sha256"] = file_hash(criteria)
        source, frozen = prepare(fixture, out, 24)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        labels = manifest["labels"]
        check(
            len(read_labels(manifest_path.parent / labels["path"], labels["sha256"]))
            == manifest["output_dimension"]
        )
        installed = distribution("onnxruntime-gpu" if mode == "mixed" else "onnxruntime")
        check(
            Path(installed.locate_file("onnxruntime/__init__.py")).resolve() == Path(ort.__file__).resolve()
        )
        check(ort.__version__ == installed.version == manifest["runtime_versions"]["onnxruntime"])
        check(all(version(pkg) == manifest["runtime_versions"][pkg] for pkg in ("numpy", "Pillow")))
        if mode == "mixed":
            report["gpu_background_mib"] = gpu_mib()
            check(report["gpu_background_mib"] <= 8192, "WD GPU background above 8 GiB")
            check(CUDA in ort.get_available_providers(), "CUDA provider unavailable")
        weights_path = manifest_path.parent / manifest["weights"]["path"]
        expected = [CUDA, CPU] if mode == "mixed" else [CPU]
        report.update(
            dist=installed.metadata["Name"],
            runtime=ort.__version__,
            manifest_sha256=file_hash(manifest_path),
            samples=frozen,
            providers=expected,
            rounds=[],
        )

        def session(weights, *, profiling=False, strict=False):
            options = ort.SessionOptions()
            options.intra_op_num_threads = 4
            if profiling:
                options.enable_profiling = True
                options.profile_file_prefix = str(out / "ort-profile")
            if strict:
                options.add_session_config_entry("session.disable_cpu_ep_fallback", "1")
            providers = [(CUDA, CUDA_OPTIONS)] if mode == "mixed" else [CPU]
            if mode == "mixed" and not strict:
                providers.append(CPU)
            engine = ort.InferenceSession(
                weights, sess_options=options, providers=providers, enable_fallback=False
            )
            check(engine.get_providers() == ([CUDA] if strict else expected), "Unexpected provider list")
            return engine

        def infer(engine, array):
            scores = engine.run(None, {engine.get_inputs()[0].name: array})[0]
            check(scores.shape == (1, manifest["output_dimension"]) and np.all(np.isfinite(scores)))
            check(np.all((0 <= scores) & (scores <= 1)), "Not a probability vector")
            return scores[0]

        vectors = []
        evidence = []
        monitor.start()
        for attempt in range(2):
            monitor.step(f"cold session {attempt}")
            started = time.perf_counter()
            weights = weights_path.read_bytes()
            check(hashlib.sha256(weights).hexdigest() == manifest["weights"]["sha256"])
            engine = session(weights)
            load_seconds = time.perf_counter() - started
            per_image = []
            for name, item in frozen.items():
                monitor.step(f"predicting {name}")
                t0 = time.perf_counter()
                raw = (source / name).read_bytes()
                check(hashlib.sha256(raw).hexdigest() == item["sha256"])
                arr = preprocess_image(raw, manifest["preprocess"])
                t1 = time.perf_counter()
                scores = infer(engine, arr)
                t2 = time.perf_counter()
                per_image.append({"file": name, "prepare": t1 - t0, "inference": t2 - t1, "total": t2 - t0})
                if attempt == 0:
                    vectors.append(scores)
                    evidence.append(hashlib.sha256(arr.tobytes()).hexdigest())
            report["rounds"].append(
                {
                    "load_seconds": load_seconds,
                    "total_seconds": time.perf_counter() - started,
                    "images": per_image,
                }
            )
            del engine
        if mode == "mixed":
            monitor.step("strict GPU negative and provider profiling")
            try:
                session(weights, strict=True)
            except Exception as exc:
                message = str(exc)
                check(
                    "assigned to the default CPU EP" in message, "Strict GPU was rejected for another reason"
                )
                report["strict_gpu"] = {"status": "REJECTED_CPU_NODES", "error": message}
            else:
                report["strict_gpu"] = {"status": "CUDA_SESSION_CREATED"}
            engine = session(weights, profiling=True)
            infer(engine, arr)
            raw_profile = Path(engine.end_profiling())
            del engine
            rows = json.loads(raw_profile.read_text(encoding="utf-8"))
            placed = Counter()
            spans = defaultdict(float)
            for row in rows:
                if row.get("cat") == "Node" and (provider := row.get("args", {}).get("provider")):
                    placed[provider] += 1
                    spans[provider] += row["dur"]
            check(set(placed) == {CUDA, CPU}, "Profile did not prove actual mixed execution")
            report["profile"] = {
                "sha256": file_hash(raw_profile),
                "nodes": dict(placed),
                "operator_event_sum_microseconds": dict(spans),
            }
        np.save(out / "scores.npy", np.stack(vectors), allow_pickle=False)
        report.update(input_array_sha256=evidence, scores_sha256=file_hash(out / "scores.npy"))
        monitor.stop()
        check(report["peak_rss_bytes"] <= 4 * 2**30, "WD RSS exceeded 4 GiB diagnostic gate")
        report["status"] = "COLLECTED"
    except Exception as exc:
        report.update(status="ERROR", error=str(exc))
        raise
    finally:
        monitor.stopped.set()
        atomic_report(result, report)


def compare(cpu, mixed, manifest_path, criteria):
    def read(directory):
        report = json.loads((directory / "wd-run.json").read_text(encoding="utf-8"))
        check(
            report["status"] == "COLLECTED" and file_hash(directory / "scores.npy") == report["scores_sha256"]
        )
        return report, np.load(directory / "scores.npy", allow_pickle=False)

    c, x = read(cpu)
    g, y = read(mixed)
    check(c["manifest_sha256"] == g["manifest_sha256"] == file_hash(manifest_path))
    check(c["criteria_sha256"] == g["criteria_sha256"] == file_hash(criteria))
    check(c["samples"] == g["samples"] and c["input_array_sha256"] == g["input_array_sha256"])
    m = json.loads(manifest_path.read_text(encoding="utf-8"))
    m["label_data"] = read_labels(manifest_path.parent / m["labels"]["path"], m["labels"]["sha256"])
    check(x.shape == y.shape == (24, m["output_dimension"]))
    diff = np.abs(x.astype(np.float64) - y)
    overall = error_statistics(diff)
    by_category = {
        cat: error_statistics(diff[:, [label["category"] == cat for label in m["label_data"]]])
        for cat in m["default_thresholds"]
    }
    by_image = {name: error_statistics(row) for name, row in zip(c["samples"], diff, strict=True)}
    policy = {
        "thresholds": m["default_thresholds"],
        "enabled_categories": list(m["default_thresholds"]),
        "margin": 0.05,
        "mutual_exclusions": [],
    }
    exclusive = policy | {
        "mutual_exclusions": [[r["label_id"] for r in m["label_data"] if r["category"] == "rating"]]
    }
    vocabulary = {"namespace": "b3d", "mappings": {}}
    profile = {"profile_id": "wd-quality", "fingerprint": c["manifest_sha256"]}
    x_rows, y_rows = (
        {
            name: ({"scores": row.tolist()}, {"prediction_id": name, "created_at": ""}, "")
            for name, row in zip(c["samples"], matrix, strict=True)
        }
        for matrix in (x, y)
    )
    labels = {
        name: compare_labels(m, profile, vocabulary, selected, x_rows, y_rows)
        for name, selected in (("b3d", policy), ("rating_exclusive", exclusive))
    }

    def wall(report):
        return statistics.median(row["total_seconds"] for row in report["rounds"])

    def warm_p95(report):
        return float(
            np.quantile([i["inference"] for row in report["rounds"] for i in row["images"][1:]], 0.95)
        )

    perf = wall(g) <= 0.85 * wall(c) and warm_p95(g) <= warm_p95(c)
    numeric = (
        overall["mean"] <= 0.0015
        and overall["p99"] <= 0.010
        and overall["max"] <= 0.040
        and all(r["p99"] <= 0.015 for r in (*by_image.values(), *by_category.values()))
    )
    return {
        "status": "PASS_DIAGNOSTIC"
        if perf and numeric and all(r["pass"] for r in labels.values())
        else "NOT_ADMITTED",
        "criteria_sha256": file_hash(criteria),
        "perf_pass": perf,
        "numeric_pass": numeric,
        "wall_seconds": {"cpu": wall(c), "mixed": wall(g)},
        "warm_p95_seconds": {"cpu": warm_p95(c), "mixed": warm_p95(g)},
        "overall_absolute_error": overall,
        "categories": by_category,
        "images": by_image,
        "profiles": labels,
        "cpu_report_sha256": file_hash(cpu / "wd-run.json"),
        "mixed_report_sha256": file_hash(mixed / "wd-run.json"),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("manifest", "criteria", "output"):
        parser.add_argument(f"--{arg}", type=Path, required=True)
    parser.add_argument("--mode", choices=("cpu", "mixed", "compare"), required=True)
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--cpu", type=Path)
    parser.add_argument("--mixed", type=Path)
    args = parser.parse_args()
    if args.mode == "compare":
        atomic_report(args.output, compare(args.cpu, args.mixed, args.manifest, args.criteria))
    else:
        measure(
            args.manifest.resolve(), args.fixture.resolve(), args.output.resolve(), args.mode, args.criteria
        )
