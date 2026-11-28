from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from pvi_core.kernel.rendition_jobs import BACKFILL_VERSION, VERSION


def test_interactive_claim_with_aging_and_fifo_setting(container, monkeypatch):
    jobs = container.jobs
    clock = datetime.now(timezone.utc)

    def enqueue(offset, kind):
        with container.store.write() as tx:
            if kind == "selection":
                job = jobs.submit_member_selection(tx, f"synthetic-selection-{offset}")
            elif kind in {VERSION, BACKFILL_VERSION}:
                job = jobs.submit_rendition(tx, {"input_version": kind})
            else:
                job = jobs.submit_people(tx, {"assets": [str(offset)]})
            tx.connection.execute(
                text("UPDATE jobs SET created_at=:created_at WHERE job_id=:job_id"),
                {"created_at": (clock + timedelta(seconds=offset)).isoformat(timespec="microseconds"),
                 "job_id": job["job_id"]},
            )
            return job["job_id"]

    def claim(expected):
        job = jobs.claim("synthetic-scheduler")
        assert job["job_id"] == expected
        with container.store.write() as tx:
            jobs.finish(tx, job["job_id"], job["lease_token"], "SUCCEEDED")

    recent = enqueue(-30, "people")
    backfill = enqueue(-25, BACKFILL_VERSION)
    interactive = enqueue(-20, "selection")
    claim(interactive)
    aged = enqueue(-125, "people")
    next_interactive = enqueue(-10, VERSION)
    claim(aged)
    claim(next_interactive)
    last_interactive = enqueue(-5, "selection")
    monkeypatch.setattr(jobs, "interactive_aging_seconds", 0)
    claim(recent)
    claim(backfill)
    claim(last_interactive)
