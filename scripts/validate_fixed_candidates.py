"""Read-only real-encoder fixed-pool smoke; optionally prepare unreviewed candidates.

Never creates judgments, confirms groups, freezes snapshots or claims domain quality.
"""

import argparse
import json
import time
from pathlib import Path

from filelock import FileLock

from pvi_core.bootstrap.container import build
from pvi_core.evaluation.annotation import digest
from pvi_core.platform.config import load_settings
from services.worker.main import run_worker


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    settings = load_settings(args.config)
    with FileLock(str(settings.data_dir / "app.lock"), timeout=0):
        c = build(settings)
        pid = args.project_id
        with c.store.read() as tx:
            before = digest(c.annotations.repo.rows(tx, "events"))
            query_before = digest(c.annotations.queries(tx, pid))
            reviews_before = digest(c.annotations.pool(tx, pid))
            pool = c.annotations.pool(tx, pid)
            grouping = c.evaluation.grouping(tx, pid)
            candidates = c.search.retrieval_candidates(tx)
            pending = [j for j in c.jobs.list(tx, limit=200)["items"] if j["state"] in {"QUEUED", "RUNNING"}]
        if not grouping["candidate_ready"] and not pending:
            with c.store.write() as tx:
                job = c.evaluation.queue_candidates(tx, pid)
            run_worker(c, once=True)
            with c.store.read() as tx:
                assert c.jobs.get(tx, job["job_id"])["state"] == "SUCCEEDED"
        active = c.search.status()
        reports = []
        seen = set()
        ids = [a["asset_id"] for a in pool]
        for candidate in candidates:
            if candidate["encoder_fingerprint"] in seen or candidate["asset_count"] < len(pool):
                continue
            seen.add(candidate["encoder_fingerprint"])
            started = time.perf_counter()
            c.search.verify_candidate(candidate)
            for query in ("蓝色天空和白云", "a person indoors"):
                result = c.search.rank_fixed(candidate, ids, query)
                assert len(result["asset_ids"]) == len(ids) and set(result["asset_ids"]) == set(ids)
            reports.append(
                {
                    "model": candidate["display_name"],
                    "fingerprint": candidate["encoder_fingerprint"],
                    "pool_count": len(ids),
                    "query_count": 2,
                    "elapsed_seconds_including_load": round(time.perf_counter() - started, 3),
                    "status": "PASS",
                }
            )
        assert c.search.status() == active
        with c.store.read() as tx:
            assert digest(c.annotations.repo.rows(tx, "events")) == before
            assert digest(c.annotations.queries(tx, pid)) == query_before
            assert digest(c.annotations.pool(tx, pid)) == reviews_before
            grouping = c.evaluation.grouping(tx, pid)
        output = {
            "fixed_pool_candidates": reports,
            "active_index_unchanged": True,
            "human_judgments_unchanged": True,
            "query_reviews_unchanged": True,
            "asset_reviews_unchanged": True,
            "candidate_pairs": grouping["stats"]["pairs_total"],
            "groups_confirmed": grouping["confirmed"],
            "domain_quality": "NOT_RUN",
            "release_gate": "NOT_RUN",
        }
        args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(output))
        c.store.engine.dispose()


if __name__ == "__main__":
    main()
