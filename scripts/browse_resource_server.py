"""Isolated B3c benchmark fixture. Never accepts user paths or production data."""

import hashlib
import platform
import tempfile
import threading
import time
from pathlib import Path

import psutil
import uvicorn
from PIL import Image, ImageDraw

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import APIConfig, Settings
from services.api.app import create_app
from services.worker.main import run_worker

root = Path(tempfile.mkdtemp(prefix="pvi-b3c-resource-"))
source = root / "images"
source.mkdir()
samples = []
for i in range(21):
    size = [(512, 768), (768, 512), (2048, 1536), (4096, 2048)][i % 4]
    if i == 19:
        size = (6144, 5120)
    if i == 20:
        size = (8000, 5000)
    image = Image.new("RGB", size, (i * 11 % 255, 90, 110))
    ImageDraw.Draw(image).text((20, 20), f"B3c synthetic {i}", fill="white")
    path = source / f"image-{i:02d}.jpg"
    image.save(path, quality=90)
    image.close()
    samples.append(
        {
            "name": path.name,
            "size": size,
            "bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    )
c = build(Settings(data_dir=root / "data", api=APIConfig(port=8890)), initialize=True)
with c.store.write() as tx:
    library = c.assets.register(tx, str(source), "synthetic resource images")
    c.workflows.queue(tx, library["library_id"], True)
run_worker(c, once=True)

background = build(Settings(data_dir=root / "background-data"), initialize=True)
with background.store.write() as tx:
    other = background.assets.register(tx, str(source), "separate-store background scans")
stop, busy = threading.Event(), threading.Event()
completed = 0
scan_intervals = []
scan_errors = []
scan_active = False


def work():
    global completed, scan_active
    while not stop.wait(0.05):
        if busy.is_set():
            with background.store.write() as tx:
                background.workflows.queue(tx, other["library_id"], True)
            start = time.monotonic()
            scan_active = True
            try:
                run_worker(background, once=True)
                completed += 1
            except Exception as exc:
                scan_errors.append(type(exc).__name__)
            finally:
                scan_intervals.append({"start": start, "end": time.monotonic()})
                scan_active = False


app = create_app(c, "resource-test")


@app.get("/api/__resource/lab")
def lab():
    from fastapi.responses import HTMLResponse

    return HTMLResponse(
        "<!doctype html><html><head><title>Isolated synthetic media lab</title></head><body><main id='lab'></main></body></html>"
    )


@app.get("/api/__resource/cached-thumbnail/{asset_id}")
def cached_thumbnail(asset_id: str):
    from fastapi.responses import Response

    return Response(c.assets.thumbnail(asset_id), media_type="image/png")


@app.middleware("http")
async def synthetic_private_cache(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/__resource/cached-thumbnail/") and response.status_code == 200:
        # Test-only immutable generated images, still behind the fixture's bearer check.
        response.headers["Cache-Control"] = "private, max-age=600, immutable"
        response.headers["Vary"] = "Authorization"
    return response


@app.get("/api/__resource/facts")
def facts():
    return {
        "samples": samples,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpu_count": psutil.cpu_count(),
        "physical_memory": psutil.virtual_memory().total,
        "max_pixels": c.settings.images.max_pixels,
        "thumbnail_size": c.settings.images.thumbnail_size,
        "background_scans_completed": completed,
        "busy": busy.is_set(),
        "scan_active": scan_active,
        "scan_intervals": list(scan_intervals),
        "scan_errors": list(scan_errors),
    }


@app.post("/api/__resource/busy")
def set_busy(body: dict):
    busy.set() if body.get("enabled") is True else busy.clear()
    return {
        "busy": busy.is_set(),
        "scan_active": scan_active,
        "scan_intervals": list(scan_intervals),
        "scan_errors": list(scan_errors),
        "completed": completed,
    }


@app.post("/api/__resource/rss")
def rss(body: dict):
    # Explicit browser process IDs from the test's own CDP connection; no process inventory/path output.
    rows = []
    for pid in body.get("pids", [])[:32]:
        if type(pid) is not int:
            continue
        try:
            p = psutil.Process(pid)
            rows.append({"pid": pid, "name": p.name(), "rss": p.memory_info().rss})
        except psutil.Error:
            pass
    return {"processes": rows, "rss": sum(r["rss"] for r in rows), "time": time.time()}


# Move the five test-only routes before the SPA fallback.
for _ in range(5):
    app.router.routes.insert(0, app.router.routes.pop())
thread = threading.Thread(target=work, daemon=True)
thread.start()
media_worker = threading.Thread(target=run_worker, args=(c, stop), daemon=True)
media_worker.start()
try:
    uvicorn.run(app, host="127.0.0.1", port=8890, access_log=False)
finally:
    stop.set()
    thread.join(timeout=30)
    media_worker.join(timeout=30)
    c.store.engine.dispose()
    background.store.engine.dispose()
