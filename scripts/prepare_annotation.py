"""Build private offline annotation pages or validate an explicitly exported submission."""

import argparse
import base64
import json
import random
from pathlib import Path

from pvi_core.bootstrap.container import build
from pvi_core.evaluation.annotation import digest, evaluate_development, validate_submission
from pvi_core.platform.config import load_settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--package", type=Path)
    parser.add_argument("--submission", type=Path)
    parser.add_argument("--evaluate-development", action="store_true")
    args = parser.parse_args()
    if args.submission:
        package = json.loads(args.package.read_text(encoding="utf-8"))
        submission = json.loads(args.submission.read_text(encoding="utf-8"))
        report = (
            evaluate_development(package, submission, json.loads(args.bundle.read_text(encoding="utf-8")))
            if args.evaluate_development
            else validate_submission(package, submission)
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    root = args.output_dir.resolve()
    repo = Path(__file__).resolve().parents[1]
    if root.is_relative_to(repo):
        raise ValueError("Private annotation output must be outside repository")
    root.mkdir(parents=True, exist_ok=True)
    c = build(load_settings(args.config))
    bundle = json.loads(args.bundle.read_text(encoding="utf-8"))
    with c.store.write() as tx:
        c.sealed_access.g.record(
            tx,
            [q for q in bundle["queries"] if q["split"] == "development"],
            "DEVELOPMENT",
            "legacy-development-export",
        )
    assets = []
    for a in bundle["assets"]:
        with c.store.read() as tx:
            detail = c.assets.detail(tx, a["asset_id"])
        assets.append(
            {
                "asset_id": a["asset_id"],
                "sha256": detail["sha256"],
                "dhash": detail["phash"],
                "image": "data:image/png;base64,"
                + base64.b64encode(c.assets.thumbnail(a["asset_id"])).decode(),
            }
        )
    random.Random(42).shuffle(assets)
    candidates = []
    for i, a in enumerate(assets):
        for b in assets[i + 1 :]:
            if a["dhash"] and b["dhash"]:
                distance = (int(a["dhash"], 16) ^ int(b["dhash"], 16)).bit_count()
                if distance <= 8:
                    candidates.append({"a": a["asset_id"], "b": b["asset_id"], "distance": distance})
    template = (Path(__file__).parent / "annotation.html").read_text(encoding="utf-8")
    for split in ("development",):
        package = {
            "format_version": 1,
            "dataset_version": bundle["dataset_version"],
            "split": split,
            "protocol": "full-pool-0-1-2-v1",
            "status": "DRAFT_NOT_FROZEN",
            "assets": assets,
            "near_duplicate_candidates": candidates,
            "queries": [q for q in bundle["queries"] if q["split"] == split],
        }
        package["package_id"] = digest(package)
        target = root / split
        target.mkdir(exist_ok=True)
        (target / "package.json").write_text(json.dumps(package, ensure_ascii=False), encoding="utf-8")
        serialized = json.dumps(package, ensure_ascii=False).replace("<", "\\u003c").replace("&", "\\u0026")
        (target / "annotate.html").write_text(template.replace("__PACKAGE__", serialized), encoding="utf-8")
    c.store.engine.dispose()
    print("Development-only compatibility export created; sealed TEST export is disabled.")


if __name__ == "__main__":
    main()
