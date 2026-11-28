"""Local HTTP performance protocol. Private sample only; aggregate output."""

import argparse
import json
import math
import multiprocessing as mp
import secrets
import socket
import threading
import time
from pathlib import Path

import httpx
import psutil
import uvicorn

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import load_settings
from services.api.app import create_app
from services.worker.main import run_worker


def busy_encoder(config, ready, stop, counter):
    c = build(load_settings(Path(config)))
    encoder = c.indexing.desired_encoder()
    encode = encoder.images

    def measured(images):
        ready.set()
        result = encode(images)
        with counter.get_lock():
            counter.value += 1
        return result

    encoder.images = measured
    c.indexing.cache.read = lambda *args: None  # Explicit cold-encoding workload.
    while not stop.is_set():
        with c.store.write() as tx:
            c.indexing.queue(tx)
        run_worker(c, stopping=stop, once=True)
    c.store.engine.dispose()


def serve(config, port, token, stop):
    c = build(load_settings(Path(config)))
    server = uvicorn.Server(
        uvicorn.Config(create_app(c, token), host="127.0.0.1", port=port, log_level="error", access_log=False)
    )

    def shutdown():
        stop.wait()
        server.should_exit = True

    threading.Thread(target=shutdown, daemon=True).start()
    server.run()
    c.store.engine.dispose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    c = build(load_settings(args.config))
    stop, ready = mp.Event(), mp.Event()
    counter = mp.Value("i", 0)
    child = None
    api_stop = mp.Event()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = secrets.token_urlsafe(32)
    server = mp.Process(target=serve, args=(str(args.config), port, token, api_stop))
    server.start()
    done = threading.Event()
    peak = [0]

    def sample():
        while not done.wait(0.02):
            try:
                process = psutil.Process()
                peak[0] = max(
                    peak[0],
                    sum(
                        p.memory_info().rss
                        for p in [process, *process.children(recursive=True)]
                        if p.is_running()
                    ),
                )
            except psutil.Error:
                pass

    monitor = threading.Thread(target=sample, daemon=True)
    monitor.start()
    reports = []
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60, trust_env=False) as api:
            deadline = time.monotonic() + 30
            while True:
                try:
                    if api.get("/api/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if time.monotonic() > deadline:
                    raise RuntimeError("API startup timeout")
                time.sleep(0.1)
            api.headers["Authorization"] = f"Bearer {token}"
            cold_start = time.perf_counter()
            cold = api.post("/api/search/visual", json={"text": "蓝色天空", "top_k": 20})
            cold_seconds = time.perf_counter() - cold_start
            if cold.status_code != 200:
                raise RuntimeError("Cold query failed")
            for condition in ("idle", "busy_encoding"):
                if condition != "idle":
                    child = mp.Process(target=busy_encoder, args=(str(args.config), ready, stop, counter))
                    child.start()
                    if not ready.wait(60):
                        raise RuntimeError("Encoder worker failed to become ready")
                timings, errors = [], []
                before = counter.value
                for i in range(130):
                    started = time.perf_counter()
                    response = api.post(
                        "/api/search/visual",
                        json={
                            "text": ("蓝色天空和白云", "a person in a forest", "温暖的室内光线")[i % 3],
                            "top_k": 20,
                        },
                    )
                    elapsed = time.perf_counter() - started
                    if i >= 30:
                        if response.status_code == 200:
                            timings.append(elapsed)
                        else:
                            errors.append(response.status_code)
                values = sorted(timings)
                p95 = values[math.ceil(len(values) * 0.95) - 1] if values else None
                reports.append(
                    {
                        "condition": condition,
                        "warmup": 30,
                        "requests": 100,
                        "successful": len(values),
                        "errors": errors,
                        "p50_seconds": values[len(values) // 2] if values else None,
                        "p95_seconds": p95,
                        "concurrent_encoded_batches": counter.value - before,
                        "latency_gate": "PASS" if len(values) == 100 and p95 <= 3 else "FAIL",
                    }
                )
                print(condition, reports[-1], flush=True)
    finally:
        stop.set()
        if child:
            child.join(15)
            if child.is_alive():
                child.terminate()
                child.join()
        api_stop.set()
        server.join(10)
        if server.is_alive():
            server.terminate()
            server.join()
        done.set()
        monitor.join()
    assets, _ = c.search.all_assets()
    report = {
        "protocol": "30 warmup + 100 loopback HTTP requests per condition; batch=4 threads=4 CPU",
        "transport": "Uvicorn + httpx loopback TCP; includes middleware/DTO/serialization; excludes browser/image download",
        "busy_workload": "real run_worker in independent process; forced encoding cache miss; actual batches/checkpoints/SQLite writes",
        "cold_query_seconds": cold_seconds,
        "asset_count": len(assets),
        "active": c.search.status(),
        "results": reports,
        "peak_process_tree_rss_bytes_sampled_20ms": peak[0],
        "physical_memory_bytes": psutil.virtual_memory().total,
        "memory_gate": "PASS" if peak[0] < 0.7 * psutil.virtual_memory().total else "FAIL",
        "limitations": f"{len(assets)}-image capacity only; RSS sampling can miss short peaks; no GPU/full-library claim",
    }
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    c.store.engine.dispose()


if __name__ == "__main__":
    main()
