"""Isolated browser fixture server. Synthetic images only; no private library access."""

import argparse
import tempfile
import threading
from pathlib import Path

import uvicorn
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageDraw

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import uid
from pvi_core.platform.config import APIConfig, Settings
from services.api.app import create_app
from services.webui.delivery import DesktopFrontend
from services.worker.main import run_worker

parser = argparse.ArgumentParser()
parser.add_argument("--confirmed", action="store_true")
parser.add_argument("--layered", action="store_true")
parser.add_argument("--vision", action="store_true")
parser.add_argument("--tagger", action="store_true")
parser.add_argument("--selection", action="store_true")
parser.add_argument("--sealed-execution", action="store_true")
parser.add_argument("--port", type=int, default=8877)
args = parser.parse_args()
root = Path(tempfile.mkdtemp(prefix="pvi-e2e-"))
source = root / "source"
source.mkdir()
colors = ["#8c9cde", "#599d93", "#c49579", "#c3a0c8", "#7197bf", "#ada075"]
for i in range(42 if args.selection else 6):
    color = colors[i % len(colors)]
    size = (
        ((2400, 1600) if i % 2 == 0 else (1600, 2400))
        if args.layered
        else (320, 400)
        if i % 2 == 0
        else (400, 280)
    )
    image = Image.new("RGB", size, color)
    drawing = ImageDraw.Draw(image)
    drawing.ellipse((40, 50, 220, 230), fill="#e8e5df")
    drawing.rectangle((90, 170, 300, 350), fill="#323e50")
    drawing.text((18, 18), f"Synthetic test image {i + 1}", fill="white")
    folder = source / "测试目录" if args.selection and i == 41 else source
    folder.mkdir(exist_ok=True)
    image.save(folder / f"test-{i + 1}.png")
(source / "broken.jpg").write_bytes(b"invalid test fixture")
(source / "clip.mp4").write_bytes(b"not a real video; should be skipped")
factory = None
if args.vision:
    from synthetic_encoder import SyntheticEncoder

    factory = SyntheticEncoder
c = build(
    Settings(
        data_dir=root / "data",
        api=APIConfig(port=args.port),
        modules={
            "vision": args.vision,
            "evaluation_sealed_execution": args.sealed_execution,
            "taxonomy": args.tagger or args.confirmed,
            "vision_tagger": args.tagger,
            "collections": args.tagger or args.selection or args.confirmed,
        },
        encoder={"weights_path": str(root / "synthetic-test-model"), "experimental": True},
    ),
    initialize=True,
    encoder_factory=factory,
    tagger_factory=__import__("synthetic_tagger").SyntheticTagger if args.tagger else None,
)
if args.tagger:
    from synthetic_tagger import register_synthetic_tagger

    model, manifest_path, _ = register_synthetic_tagger(c, root)
    import json
    import shutil

    from pvi_core.vision.tagging import file_hash

    other = root / "synthetic-second"
    shutil.copytree(manifest_path.parent, other)
    definition = json.loads((other / "manifest.json").read_text())
    definition["tagger_id"] = "synthetic-second"
    weights = other / definition["weights"]["path"]
    weights.write_bytes(b"synthetic second browser model; not executable")
    definition["weights"]["sha256"] = file_hash(weights)
    (other / "manifest.json").write_text(json.dumps(definition))
    c.taggers.register(other / "manifest.json")
    (source / "test-1.xmp").write_text(
        '<x xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><dc:subject><rdf:Bag><rdf:li>legacy_synthetic</rdf:li></rdf:Bag></dc:subject></x>',
        encoding="utf-8",
    )
c.store.begin_epoch()
c.store.touch_runtime("worker", uid(), c.store.epoch(), "synthetic-e2e")
with c.store.write() as tx:
    library = c.assets.register(tx, str(source), "测试图片库")
    c.workflows.queue(tx, library["library_id"], True)
run_worker(c, once=True)
if args.vision:
    assets, _ = c.search.all_assets()
    with c.store.read() as tx:
        metadata = c.assets.annotation_availability(tx, [a["asset_id"] for a in assets])
    pairs = [
        ((int(a["dhash"], 16) ^ int(b["dhash"], 16)).bit_count(), a, b)
        for i, a in enumerate(metadata.values())
        for b in list(metadata.values())[i + 1 :]
    ]
    _, a, b = min(pairs, key=lambda row: row[0])
    c.annotations.templates["synthetic-b"] = {
        "name": "合成 B 工作台",
        "version": "1",
        "assets": [{"asset_id": v["asset_id"], "sha256": v["sha256"]} for v in (a, b)],
        "queries": [{"text": "合成画面", "language": "zh", "category": "SCENE", "intent_id": "synthetic"}],
    }
    # A reviewed development pool supplies only images/groups, never TEST queries.
    from pvi_core.evaluation.annotation import digest

    with c.store.write() as tx:
        prepared = c.annotations.create(
            tx, "封存来源分组", {"template_id": "synthetic-b", "template_version": "1"}
        )
    run_worker(c, once=True)
    pid = prepared["project_id"]
    with c.store.read() as tx:
        pairs_to_review = c.evaluation.candidates(tx, pid)
        members_to_review = c.annotations.pool(tx, pid)
    for pair in pairs_to_review:
        body = {"expected_pair_revision": 0, "decision": "DIFFERENT"}
        body["_verified_preview"] = c.evaluation.verify_pair_previews(pid, pair["pair_id"], body)
        with c.store.write() as tx:
            c.evaluation.review_pair(tx, pid, pair["pair_id"], body)
    for member in members_to_review:
        body = {"expected_review_revision": 0, "reviewed": True}
        body["_verified_preview"] = c.evaluation.verify_member_preview(pid, member["asset_id"], body)
        with c.store.write() as tx:
            c.evaluation.review_asset(tx, pid, member["asset_id"], body)
    with c.store.write() as tx:
        current = c.evaluation.grouping(tx, pid)
        c.evaluation.confirm(tx, pid, {"expected_cluster_revision": current["cluster_revision"]})
        c.indexing.queue(tx)
    run_worker(c, once=True)
    for i in range(1, 12):
        source = {
            "name": f"合成封存来源 {i}",
            "source_project_id": pid,
            "history_reviewed": True,
            "queries": [
                {
                    "text": f"封存合成查询 {i}",
                    "intent_id": f"sealed-fixture-{i}",
                    "language": "zh",
                    "category": "COMPOSITION",
                }
            ],
        }
        if i == 8:
            source["queries"].append(
                {
                    "text": "第二条封存构图查询",
                    "intent_id": "sealed-fixture-8-second",
                    "language": "zh",
                    "category": "COMPOSITION",
                }
            )
        c.sealed_access.sources[f"sealed-{i}"] = {**source, "version": digest(source)}
stop = threading.Event()
paused = threading.Event()
worker_lock = threading.Lock()


def fixture_worker():
    while not stop.wait(0.05):
        with worker_lock:
            if not paused.is_set():
                run_worker(c, stop, once=True)


# Legacy UI fixtures remain reproducible without exposing a production fallback.
fixture_app = create_app(c, "browser-test-session")
fixture_app.user_middleware = [m for m in fixture_app.user_middleware if m.cls is not DesktopFrontend]
legacy_dist = Path(__file__).resolve().parents[1] / "apps/web/dist"
fixture_app.mount("/assets", StaticFiles(directory=legacy_dist / "assets"), name="legacy-test-assets")

@fixture_app.get("/{path:path}")
def legacy_page(path: str):
    return FileResponse(legacy_dist / "index.html")


# Historical suites deliberately retain the pre-layered path. New --layered
# fixtures use the production capability response without this compatibility mask.
if not args.layered:
    capability_route = next(r for r in fixture_app.routes if getattr(r, "path", None) == "/api/capabilities")
    production_capabilities = capability_route.dependant.call

    def legacy_capabilities():
        result = production_capabilities()
        for feature in ("continuous_browse_v1", "layered_browse_v1"):
            result["features"][feature] = {
                "available": False,
                "execution_available": False,
                "reason_code": "LEGACY_COMPATIBILITY_FIXTURE",
            }
        return result

    capability_route.dependant.call = legacy_capabilities


@fixture_app.post("/api/__fixture/control")
def fixture_control(body: dict):
    # Exists ONLY in this synthetic launcher; production create_app never registers it.
    if set(body) - {"paused", "taxonomy", "vision_tagger", "collections"} or any(
        type(v) is not bool for v in body.values()
    ):
        from pvi_core.kernel.types import PVIError

        raise PVIError("INVALID_FIXTURE_CONTROL", "Invalid synthetic fixture control", 422)
    if "paused" in body:
        paused.set() if body["paused"] else paused.clear()
        if body["paused"]:
            with worker_lock:
                pass
    if "taxonomy" in body:
        c.tags.enabled = body["taxonomy"]
    if "vision_tagger" in body:
        c.tagging.enabled = body["vision_tagger"]
    if "collections" in body:
        c.settings.modules.collections = body["collections"]
        c.collections.enabled = body["collections"]
        c.manual_member_batches.reconcile()
    if set(body) & {"taxonomy", "vision_tagger", "collections"}:
        with c.store.write() as tx:
            c.store.bump(tx, "capability")
    return {
        "paused": paused.is_set(),
        "taxonomy": c.tags.enabled,
        "vision_tagger": c.tagging.enabled,
        "collections": c.settings.modules.collections,
    }


if args.layered:

    @fixture_app.post("/api/__fixture/renditions/reset")
    def reset_renditions(body: dict):
        # Generated fixture cache only. Worker must be paused to avoid racing publication.
        if not paused.is_set():
            from pvi_core.kernel.types import PVIError

            raise PVIError("FIXTURE_BUSY", "Pause fixture worker before clearing generated cache", 409)
        cache = c.assets.files.renditions.root.resolve()
        if not cache.is_relative_to(root.resolve()):
            raise ValueError("fixture cache escaped root")
        count = 0
        for path in cache.iterdir():
            if path.suffix in {".bin", ".json"} and path.is_file() and not path.is_symlink():
                path.unlink()
                count += 1
        return {"removed": count}


@fixture_app.get("/api/__fixture/initialization-facts")
def initialization_facts():
    from sqlalchemy import text

    with c.store.read() as tx:
        return {
            table: tx.connection.execute(text("SELECT count(*) FROM " + table)).scalar_one()
            for table in (
                "tagger_manifests",
                "tag_prediction_profiles",
                "tag_model_sources",
                "tag_source_sets",
                "tag_source_builds",
            )
        }


# Register before the SPA fallback while retaining create_app's session middleware.

for _ in range(3 if args.layered else 2):
    fixture_app.router.routes.insert(0, fixture_app.router.routes.pop())

thread = threading.Thread(target=fixture_worker, daemon=True)
thread.start()
try:
    uvicorn.run(fixture_app, host="127.0.0.1", port=args.port, access_log=False)
finally:
    stop.set()
    thread.join(timeout=10)
    c.store.engine.dispose()
