import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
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


def test_narrow_poll_validates_current_lease_and_cancellation(container):
    from pvi_core.kernel.types import PVIError

    with container.store.write() as tx:
        queued = container.jobs.submit_people(tx, {"assets": []})
    job = container.jobs.claim("fixture")
    jid, token = job["job_id"], job["lease_token"]
    assert jid == queued["job_id"]
    with container.store.read() as tx:
        assert not container.jobs.cancellation_requested(tx, jid, token)
        with pytest.raises(PVIError, match="lease") as lost:
            container.jobs.cancellation_requested(tx, jid, "old-token")
        assert lost.value.code == "LEASE_LOST"
    with container.store.write() as tx:
        container.jobs.cancel(tx, jid)
    with container.store.read() as tx:
        assert container.jobs.cancellation_requested(tx, jid, token)


@pytest.mark.parametrize(("kind", "payload", "route"), [
    ("assets.scope_prepare", {"preparation_id": "old", "payload_version": 1}, "plain"),
    ("assets.scope_prepare", {"preparation_id": "old", "payload_version": 2, "tag_context": {}}, "tagged"),
    ("workflows.scoped_ingest", {"batch_id": "old", "payload_version": 1}, "batch"),
    ("assets.scope_prepare", {"payload_version": 3}, "HANDLER_UNAVAILABLE"),
    ("assets.scope_prepare", {}, "HANDLER_UNAVAILABLE"),
    ("assets.scope_prepare", {"payload_version": 2}, "HANDOFF_CORRUPT"),
    ("assets.scope_prepare", {"payload_version": 1, "tag_context": None}, "HANDOFF_CORRUPT"),
    ("workflows.scoped_ingest", {"payload_version": 2}, "HANDLER_UNAVAILABLE"),
    ("unknown.scope", {"payload_version": 1}, "HANDLER_UNAVAILABLE"),
])
def test_persisted_scope_dispatch(container, monkeypatch, kind, payload, route):
    from services.worker.main import BackgroundStop, execute_job

    calls = []

    def stub(name):
        def run(job, stopping):
            assert isinstance(stopping, BackgroundStop) and job["resume_on_stop"]
            calls.append(name)
            with container.store.write() as tx:
                container.jobs.finish(tx, job["job_id"], job["lease_token"], "SUCCEEDED")
        return run

    monkeypatch.setattr(container.scopes, "run", stub("plain"))
    monkeypatch.setattr(container.ingest_tagging, "run_scan_request", stub("tagged"))
    monkeypatch.setattr(container.scoped_ingest, "run", stub("batch"))
    with container.store.write() as tx:
        tx.connection.execute(text("""INSERT INTO jobs(job_id, kind, payload_json, state, created_at, updated_at)
            VALUES('old', :kind, :payload, 'QUEUED', '2025-01-01', '2025-01-01')"""),
            {"kind": kind, "payload": json.dumps(payload)})
    execute_job(container, container.jobs.claim("replay"), threading.Event())
    with container.store.read() as tx:
        result = container.jobs.get(tx, "old")
    if kind in {"assets.scope_prepare", "workflows.scoped_ingest"}:
        assert not result["available_actions"]["retry"]["allowed"]
    assert result["payload"] == payload
    if route in {"plain", "tagged", "batch"}:
        assert calls == [route] and result["state"] == "SUCCEEDED"
    else:
        assert calls == [] and result["state"] == "FAILED" and result["error"]["code"] == route
