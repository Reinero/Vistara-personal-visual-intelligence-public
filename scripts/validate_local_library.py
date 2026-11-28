"""Read-only source sampling. Private copies/manifests remain outside the repository.

Usage: uv run python scripts/validate_local_library.py D:\pictures --count 200
No network, no source writes, no user preference labels are synthesized.
"""

import argparse
import hashlib
import json
import os
import random
import time
from collections import Counter, defaultdict
from pathlib import Path

from pvi_core.bootstrap.container import build, image_files
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.config import Settings
from services.worker.main import run_worker


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--count", type=int, default=200)
    args = parser.parse_args()
    if not 1 <= args.count <= 500:
        parser.error("--count must be between 1 and 500")
    base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI-validation" / uid()
    source = base / "sample-source"
    source.mkdir(parents=True)
    settings = Settings(data_dir=base / "data")
    reader = image_files(settings)
    root = reader.validate_root(str(args.root))
    groups = defaultdict(list)
    counts, years = Counter(), Counter()
    total = largest = oversized = 0
    large_image = None
    enumeration_complete = True
    try:
        for p in reader.walk(root):
            st = p.stat()
            counts[p.suffix.lower() or "<none>"] += 1
            years[time.gmtime(st.st_mtime).tm_year] += 1
            total += st.st_size
            largest = max(largest, st.st_size)
            oversized += st.st_size > settings.images.max_bytes
            if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                if st.st_size > settings.images.max_bytes:
                    large_image = p
                elif st.st_size <= 2 * 1024 * 1024:
                    groups[(time.gmtime(st.st_mtime).tm_year, p.suffix.lower())].append(p)
    except (OSError, PVIError):
        enumeration_complete = False
    rng = random.Random(42)
    for group in groups.values():
        rng.shuffle(group)
    selected = []
    while len(selected) < args.count and any(groups.values()):
        for key in sorted(groups):
            if groups[key] and len(selected) < args.count:
                selected.append(groups[key].pop())
    manifest = []
    for i, p in enumerate(selected):
        data, stat = reader.snapshot(p, root)
        digest = hashlib.sha256(data).hexdigest()
        destination = source / f"sample_{i:04d}{p.suffix.lower()}"
        destination.write_bytes(data)
        manifest.append(
            {
                "source": str(p),
                "copy": str(destination),
                "sha256": digest,
                "mtime_ns": stat.st_mtime_ns,
                "size": stat.st_size,
            }
        )
    # A private manifest is never checked into source control.
    (base / "private-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    large_result = "NOT_PRESENT"
    if large_image:
        try:
            reader.inspect(large_image, root)
        except PVIError as exc:
            large_result = exc.code
    c = build(settings, initialize=True)
    with c.store.write() as tx:
        library = c.assets.register(tx, str(source), "M0 sampled images")
        job = c.workflows.queue(tx, library["library_id"], True)
    started = time.perf_counter()
    run_worker(c, once=True)
    elapsed = time.perf_counter() - started
    with c.store.read() as tx:
        completed = c.jobs.get(tx, job["job_id"])
        asset_count = len(c.assets.list_assets(tx, [], False, "imported_desc", None, 200)["items"])
    unchanged = all(
        hashlib.sha256(Path(row["source"]).read_bytes()).hexdigest() == row["sha256"] for row in manifest
    )
    report = {
        "source_file_count": sum(counts.values()),
        "source_total_bytes": total,
        "source_largest_bytes": largest,
        "source_over_100_mib": oversized,
        "extensions": dict(counts),
        "mtime_years_utc": dict(years),
        "enumeration_complete": enumeration_complete,
        "sample_count": len(selected),
        "sample_selection": "seed=42; stratified mtime-year/extension; eligible static formats <=2 MiB",
        "sample_scan_seconds": round(elapsed, 3),
        "sample_job_state": completed["state"],
        "sample_scan_counts": completed["checkpoint"],
        "sample_distinct_available_assets": asset_count,
        "oversized_image_rejected_before_read": large_result,
        "sample_original_hashes_unchanged": unchanged,
        "semantic_quality_gate": "NOT_RUN",
        "preference_gate": "NOT_RUN",
        "private_manifest_in_repository": False,
        "network_requests": 0,
    }
    output = Path("docs/reports/M0-local-library-validation.json")
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    print("Private validation data: " + str(base))
    c.store.engine.dispose()


if __name__ == "__main__":
    main()
