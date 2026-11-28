"""Measure isolated backup and re-open at the synthetic metadata capacity tier."""

import argparse
import json
from pathlib import Path
from time import perf_counter

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.bootstrap.container import build, maintenance, maintenance_store
from pvi_core.platform.config import load_settings
from scripts.capacity_catalog_bench import PAGE, asset_id


def run(profile, target, count):
    settings = load_settings(profile)
    service = maintenance()
    target.mkdir()
    store = maintenance_store(settings)
    started = perf_counter()
    try:
        saved = service.backup(store, settings.data_dir, target / "backup")
    finally:
        store.engine.dispose()
    backed_up = perf_counter()
    restored_settings = settings.model_copy(update={"data_dir": target / "restored"})
    recovered = service.restore(target / "backup", restored_settings.data_dir)
    restored = perf_counter()
    c = build(restored_settings)
    try:
        offset = (count - 1) // PAGE * PAGE
        with c.store.read() as tx:
            result = c.assets.browse(
                tx,
                BrowseFilters().model_dump()
                | {
                    "cursor": None,
                    "page_offset": offset,
                    "limit": PAGE,
                },
            )
        ids = [row["asset_id"] for row in result["items"]]
        assert result["total_count"] == count and result["page_offset"] == offset
        assert ids == [asset_id(i) for i in range(count - offset, 0, -1)]
    finally:
        c.store.engine.dispose()
    report = {
        "assets": count,
        "scope": "synthetic catalog metadata; persisted database checksum and restored last page",
        "backup_s": backed_up - started,
        "restore_s": restored - backed_up,
        "reopen_and_check_s": perf_counter() - restored,
        "db_bytes": (target / "backup/pvi.sqlite3").stat().st_size,
        "backup_files": saved["file_count"],
        "restore_files": recovered["file_count"],
        "last_offset": offset,
        "last_page_rows": len(ids),
    }
    (target / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--count", type=int, choices=(100_000, 500_000, 1_000_000), required=True)
    args = parser.parse_args()
    run(args.profile.resolve(), args.target.resolve(), args.count)
