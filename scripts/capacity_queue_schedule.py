"""Measure real SQLite job claims with a synthetic queue and frozen work."""

import argparse
import json
from datetime import datetime, timedelta
from math import ceil
from pathlib import Path
from time import perf_counter

from sqlalchemy import text

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import now
from pvi_core.platform.config import Settings


def run(target, count, rounds):
    target.mkdir()
    c = build(Settings(data_dir=target / "data"), initialize=True)
    try:
        created = now()
        with c.store.write() as tx:
            tx.connection.execute(text(
                "INSERT INTO jobs(job_id,kind,payload_json,state,created_at,updated_at) "
                "VALUES (:id,'people.scan','{}','QUEUED',:stamp,:stamp)"
            ), [{"id": f"synthetic-backlog-{i:09}", "stamp": created} for i in range(count)])
        samples = []
        for i in range(rounds):
            with c.store.write() as tx:
                interactive = c.jobs.submit_member_selection(tx, f"synthetic-interactive-{i}")
            started = perf_counter()
            claimed = c.jobs.claim("synthetic-queue-schedule")
            samples.append(perf_counter() - started)
            assert claimed["job_id"] == interactive["job_id"]
            with c.store.write() as tx:
                c.jobs.finish(tx, claimed["job_id"], claimed["lease_token"], "SUCCEEDED")
        with c.store.write() as tx:
            foreground = c.jobs.submit_member_selection(tx, "synthetic-after-aging")
            aged = datetime.fromisoformat(now()) - timedelta(seconds=c.settings.jobs.interactive_aging_seconds + 1)
            tx.connection.execute(text("UPDATE jobs SET created_at=:stamp WHERE job_id=:id"), {
                "stamp": aged.isoformat(timespec="microseconds"), "id": "synthetic-backlog-000000000",
            })
        claimed = c.jobs.claim("synthetic-queue-schedule")
        assert claimed["job_id"] == "synthetic-backlog-000000000"
        with c.store.write() as tx:
            c.jobs.finish(tx, claimed["job_id"], claimed["lease_token"], "SUCCEEDED")
            assert c.jobs.get(tx, foreground["job_id"])["state"] == "QUEUED"
        c.jobs.interactive_aging_seconds = 0
        claimed = c.jobs.claim("synthetic-queue-schedule")
        assert claimed["job_id"] == "synthetic-backlog-000000001"
        with c.store.write() as tx:
            c.jobs.finish(tx, claimed["job_id"], claimed["lease_token"], "SUCCEEDED")
    finally:
        c.store.engine.dispose()
    ranked = sorted(samples)
    report = {
        "queued_background_jobs": count, "interactive_claims": rounds,
        "claim_seconds": samples, "p50_p95_p99_seconds": [ranked[ceil(rounds * pct) - 1] for pct in (.50, .95, .99)],
        "aged_background_claimed_first": True, "fifo_setting_restored_order": True,
    }
    (target / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("--background", type=int, default=50_000)
    parser.add_argument("--rounds", type=int, default=200)
    args = parser.parse_args()
    if args.background < 2 or args.rounds < 1:
        parser.error("Need at least two background jobs and one interactive claim")
    run(args.target.resolve(), args.background, args.rounds)
