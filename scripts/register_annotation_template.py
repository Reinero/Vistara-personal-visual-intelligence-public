"""One-time administrator bridge for an existing private M0 bundle; never imports judgments."""

import argparse
import json
import os

from filelock import FileLock

from pvi_core.bootstrap.container import build
from pvi_core.evaluation.annotation import digest
from pvi_core.platform.config import load_settings
from services.api.annotations import QueryData


def main():
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--template-id", default="m0-private-development")
    args = parser.parse_args()
    settings = load_settings(args.config)
    with (
        FileLock(str(settings.data_dir / "app.lock"), timeout=0),
        FileLock(str(settings.data_dir / "runtime" / "worker.lock"), timeout=0),
        FileLock(str(settings.data_dir / "runtime" / "model-gpu.lock"), timeout=0),
    ):
        c = build(settings)
        bundle = json.loads(args.bundle.read_text(encoding="utf-8"))
        queries = [
            QueryData(
                text=q["text"],
                language=q["language"],
                category=q.get("category", "OTHER"),
                intent_id=str(q["intent_id"]),
            ).model_dump()
            for q in bundle["queries"]
            if q["split"] == "development"
        ]
        if not 1 <= len(queries) <= 50 or not 1 <= len(bundle["assets"]) <= 500:
            raise ValueError("Unsupported pool/query size")
        with c.store.read() as tx:
            available = c.assets.annotation_availability(tx, [a["asset_id"] for a in bundle["assets"]])
        assets = []
        for a in bundle["assets"]:
            record = available.get(a["asset_id"])
            if not record or not record["readable"] or record["hidden"]:
                raise ValueError("An asset is missing, hidden or unavailable")
            assets.append({"asset_id": a["asset_id"], "sha256": record["sha256"]})
        template = {"name": "M0 私有样本 · 开发查询草案", "assets": assets, "queries": queries}
        with c.store.write() as tx:
            c.sealed_access.g.record(tx, queries, "DEVELOPMENT", "registered-development-template")
        template["version"] = digest(template)
        path = settings.data_dir / "config" / "annotation-templates.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if args.template_id in previous and previous[args.template_id] != template:
            raise ValueError("Use a new template ID for a different immutable template")
        previous[args.template_id] = template
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(previous, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        c.store.engine.dispose()
        print(
            json.dumps(
                {
                    "template_id": args.template_id,
                    "assets": len(assets),
                    "development_queries": len(queries),
                    "imported_judgments": 0,
                    "sealed_queries_exposed": 0,
                }
            )
        )


if __name__ == "__main__":
    main()
