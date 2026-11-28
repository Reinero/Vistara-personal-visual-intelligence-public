# ruff: noqa: F811
"""Independent R1 restart/session checks, synthetic isolated data only."""

from fastapi.testclient import TestClient
from test_auto_tags import tagged  # noqa: F401
from test_ingest_tagging import intake, view
from test_scoped_preparations import post
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError
from services.api.app import create_app


def test_reassembled_api_worker_keeps_receipt_and_only_retries_failed_source(dual):
    c, api, profiles, *_ = dual
    predict(dual)
    activate(dual)
    original = c.tagging.factory
    with c.store.read() as tx:
        bad = c.taggers.manifest(tx, profiles[1]["fingerprint"])["tagger_id"]

    def fail_one(manifest):
        if manifest["tagger_id"] == bad:
            raise PVIError("SYNTHETIC_TEMPORARY_FAILURE", "synthetic", 409)
        return original(manifest)

    c.tagging.factory = fail_one
    batch, accept_body, accept_key = intake(dual)
    drain(c)
    before = view(dual, batch)
    successful = next(m for m in before["source_progress"] if m["state"] == "SUCCEEDED")
    calls = []

    def recovered_factory(manifest):
        calls.append(manifest["tagger_id"])
        assert manifest["tagger_id"] == bad, "successful source cannot be inferred again after restart"
        return original(manifest)

    # Recreate all application/worker objects on the same durable directory.
    # This proves persisted recovery, not an OS-kill/lease-expiry experiment.
    c.store.engine.dispose()
    restarted = build(c.settings, tagger_factory=recovered_factory)
    try:
        with TestClient(create_app(restarted, "restarted-session")) as fresh:
            fresh.headers["Authorization"] = "Bearer restarted-session"
            same_receipt = post(fresh, "/api/ingest/batches", accept_body, accept_key)
            assert same_receipt.status_code == 202
            assert same_receipt.json() == batch
            current = view((restarted, fresh), batch)
            assert current["state"] == "PARTIAL"
            assert current["source_context"] == before["source_context"]
            route = f"/api/ingest/batches/{batch['batch_id']}/retry"
            body = {"expected_revision": current["revision"]}
            first = post(fresh, route, body, "recover-original-batch")
            assert first.status_code == 202, first.text
            assert post(fresh, route, body, "recover-original-batch").json() == first.json()
            drain(restarted)
            final = view((restarted, fresh), batch)
            assert final["state"] == "SUCCEEDED"
            assert final["publication_state"] == "CURRENT"
            assert calls == [bad]
            preserved = next(m for m in final["source_progress"] if m["source_id"] == successful["source_id"])
            assert preserved["job_id"] == successful["job_id"]
            assert final["counts"] == before["counts"]
    finally:
        restarted.store.engine.dispose()


def test_batch_failure_details_require_current_session_and_reads_do_not_schedule(dual):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    batch, _, _ = intake(dual)
    drain(c)
    result = view(dual, batch)
    job_id = result["source_progress"][0]["job_id"]
    path = f"/api/jobs/{job_id}/items?state=FAILED&state=SKIPPED&limit=20"
    with c.store.read() as tx:
        jobs_before = c.jobs.list(tx, limit=200)
    with TestClient(create_app(c, "new-session")) as fresh:
        assert fresh.get(path).status_code == 401
        assert fresh.get(path, headers={"Authorization": "Bearer test-session"}).status_code == 401
        response = fresh.get(path, headers={"Authorization": "Bearer new-session"})
        assert response.status_code == 200
        assert response.json()["items"] == []
    with c.store.read() as tx:
        assert c.jobs.list(tx, limit=200) == jobs_before
