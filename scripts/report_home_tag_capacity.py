"""Derive timing distributions and SQL plans without accessing user stores."""

import argparse
import json
import math
import sqlite3
from collections import defaultdict
from pathlib import Path

from pvi_core.workflows.browse_tag_masks import VISIBLE_IDS

LEGACY = """SELECT a.asset_id,a.width,a.height,a.format,a.created_at AS imported_at,a.thumbnail_ref,
 v.hidden,MIN(f.normalized_path) AS display_path FROM assets a JOIN asset_visibility v USING(asset_id)
 JOIN asset_files f USING(asset_id) JOIN libraries l USING(library_id)
 WHERE f.status='AVAILABLE' AND l.enabled=1 AND v.hidden=0
 GROUP BY a.asset_id ORDER BY imported_at DESC, a.asset_id DESC LIMIT 10001"""


def summarize(root):
    output = {}
    for tier in ("1000", "10000", "10001"):
        folder = root / tier
        if not (folder / "fixture.json").exists():
            continue
        records = output[tier] = {}
        for phase in ("before", "after"):
            log = folder / (phase + ".json")
            if not log.is_file():
                continue
            raw = json.loads(log.read_text(encoding="utf8"))
            groups = defaultdict(list)
            for sample in raw["samples"]:
                groups[sample["condition"] + "/" + sample["name"]].append(sample)
            records[phase] = dict(
                backend=raw.get("backend", {}).get("status"),
                adapter=raw["raw"]["status"],
                measurements={
                    key: dict(
                        n=len(rows),
                        errors=sum(r["status"] != 200 for r in rows),
                        p50=round(ms[math.ceil(len(ms) * 0.50) - 1], 1),
                        p95=round(ms[math.ceil(len(ms) * 0.95) - 1], 1),
                    )
                    for key, rows in groups.items()
                    for ms in [sorted(r["ms"] for r in rows)]
                },
            )
        db = folder / "data/db/pvi.sqlite3"
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            records["assets"] = conn.execute("SELECT count(*) FROM (" + VISIBLE_IDS + ")").fetchone()[0]
            records["model_jobs"] = conn.execute(
                "SELECT count(*) FROM jobs WHERE kind='workflows.tags.predict'"
            ).fetchone()[0]
            records["sql"] = {
                name: [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                for name, sql in (("before", LEGACY), ("after", VISIBLE_IDS))
            }
        records["data_bytes"] = sum(f.stat().st_size for f in (folder / "data").rglob("*") if f.is_file())
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.root.resolve()), ensure_ascii=False, indent=2))
