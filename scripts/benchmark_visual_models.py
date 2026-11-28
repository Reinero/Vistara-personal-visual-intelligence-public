"""Run local encoder experiments on an existing private sample; never upload images.
Creates a private annotation bundle with empty labels, NOT invented ground truth.
"""

import argparse
import gc
import json
import os
import random
import statistics
import time
from pathlib import Path

import psutil

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.worker.main import run_worker

INTENTS = [
    ("蓝色天空和白色云朵", "blue sky and white clouds"),
    ("樱花树下的人物", "a person under cherry blossoms"),
    ("海边或沙滩的风景", "a seaside or beach landscape"),
    ("城市夜景和灯光", "a city at night with lights"),
    ("室内温暖的光线", "warm lighting indoors"),
    ("绿色森林或植物", "a green forest or plants"),
    ("人物的面部特写", "a close-up portrait of a face"),
    ("穿白色衣服的人物", "a person wearing white clothes"),
    ("黑色背景的画面", "an image with a dark background"),
    ("红色为主的画面", "an image dominated by red"),
    ("白色头发的人物", "a person with white hair"),
    ("多人一起出现", "a group of people together"),
    ("山脉和自然风景", "mountains and natural scenery"),
    ("猫或其他动物", "a cat or another animal"),
    ("雨天和雨伞", "rainy weather and an umbrella"),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("sample_root", type=Path)
    parser.add_argument("--output", type=Path, default=Path("docs/reports/M0-encoder-experiments.json"))
    args = parser.parse_args()
    sample = args.sample_root.resolve()
    base = sample.parent / "visual-experiment"
    base.mkdir(exist_ok=True)
    data = base / "data"
    basic = build(Settings(data_dir=data), initialize=True)
    with basic.store.write() as tx:
        libs = basic.assets.libraries(tx)
        lib = libs[0] if libs else basic.assets.register(tx, str(sample), "M0 private sample")
        basic.workflows.queue(tx, lib["library_id"], True)
    run_worker(basic, once=True)
    basic.store.engine.dispose()
    rng = random.Random(42)
    holdout = set(rng.sample(range(15), 5))
    queries = [
        {
            "query_id": f"q{i + 1:02d}-{lang}",
            "text": text,
            "language": lang,
            "intent_id": i + 1,
            "split": "test" if i in holdout else "development",
        }
        for i, pair in enumerate(INTENTS)
        for lang, text in zip(["zh", "en"], pair)
    ]
    reports = []
    generations = {}
    private_rankings = {}
    for kind in ("chinese-clip", "siglip"):
        settings = Settings(
            data_dir=data,
            modules={"vision": True},
            encoder={
                "weights_path": str(Path(os.environ["LOCALAPPDATA"]) / "PVI-models" / kind),
                "experimental": True,
                "preset": kind,
            },
        )
        c = build(settings)
        started = time.perf_counter()
        encoder = c.indexing.desired_encoder()
        load_seconds = time.perf_counter() - started
        with c.store.write() as tx:
            job = c.indexing.queue(tx)
        started = time.perf_counter()
        run_worker(c, once=True)
        build_seconds = time.perf_counter() - started
        with c.store.read() as tx:
            finished = c.jobs.get(tx, job["job_id"])
            active = c.store.active(tx)
        if finished["state"] != "SUCCEEDED":
            raise RuntimeError(finished["error"])
        gid = finished["checkpoint"]["generation_id"]
        c.search.activate(gid, active["revision"])
        generations[kind] = gid
        latencies = []
        rankings = {}
        for query in queries:
            c.evaluation_workflows.record_development_search(query["text"])
            started = time.perf_counter()
            result = c.search.query(text_value=query["text"], top_k=20)
            latencies.append(time.perf_counter() - started)
            rankings[query["query_id"]] = [hit["asset_id"] for hit in result["results"]]
        manifest, vectors, _ = c.search.load(gid)
        self_hits = sum(
            c.search.query(asset_id=aid, exclude_self=False, top_k=1)["results"][0]["asset_id"] == aid
            for aid in manifest["asset_ids"][:10]
        )
        reports.append(
            {
                "encoder": kind,
                "fingerprint": encoder.fingerprint,
                "dimension": encoder.dimension,
                "image_count": len(manifest["asset_ids"]),
                "device": "cpu",
                "model_load_seconds": round(load_seconds, 3),
                "build_seconds": round(build_seconds, 3),
                "query_count": len(queries),
                "query_p50_seconds": round(statistics.median(latencies), 4),
                "query_p95_seconds": round(sorted(latencies)[int(0.95 * (len(latencies) - 1))], 4),
                "self_retrieval_top1": f"{self_hits}/10",
                "process_rss_after_bytes": psutil.Process().memory_info().rss,
                "domain_relevance_gate": "NOT_RUN",
                "notes": "Speed smoke only; no manual qrels, not the frozen 100-request performance gate.",
            }
        )
        private_rankings[kind] = rankings
        c.store.engine.dispose()
        del c, encoder
        gc.collect()
        print("BENCHMARK_COMPLETED", kind, flush=True)
    final_settings = Settings(
        data_dir=data,
        modules={"vision": True},
        encoder={
            "weights_path": str(Path(os.environ["LOCALAPPDATA"]) / "PVI-models" / "chinese-clip"),
            "experimental": True,
            "preset": "chinese-clip",
        },
    )
    c = build(final_settings)
    with c.store.read() as tx:
        active = c.store.active(tx)
    c.search.activate(generations["chinese-clip"], active["revision"])
    assets, _ = c.search.all_assets()
    bundle = {
        "dataset_version": f"m0-private-{len(assets)}-v2",
        "cluster_review_status": "NOT_REVIEWED",
        "queries": queries,
        "assets": [{"asset_id": a["asset_id"], "display_name": a["display_name"]} for a in assets],
        "qrels": {q["query_id"]: {} for q in queries},
        "rankings": private_rankings,
    }
    (base / "annotation-bundle.json").write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    config = base / "local.toml"
    config.write_text(
        "config_version=1\ndata_dir="
        + json.dumps(data.as_posix())
        + '\n[modules]\nvision=true\n[encoder]\npreset="chinese-clip"\nexperimental=true\ndevice="cpu"\nweights_path='
        + json.dumps(final_settings.encoder.weights_path.replace("\\", "/"))
        + "\n",
        encoding="utf-8",
    )
    output = {
        "models": reports,
        "scope": f"{len(assets)} available private sample assets, no image uploads",
        "manual_labels": "NOT_AVAILABLE",
        "default_release_gate": "NOT_PASSED",
        "experimental_active": "chinese-clip",
        "selected_reason": "Chinese interface engineering preview, not a claim of superior relevance",
    }
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("PRIVATE_CONFIG", config, flush=True)
    print(json.dumps(output, ensure_ascii=False))
    c.store.engine.dispose()


if __name__ == "__main__":
    main()
