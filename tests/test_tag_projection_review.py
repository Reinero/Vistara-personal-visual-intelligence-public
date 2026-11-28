# ruff: noqa: F811
from test_annotations_api import post
from test_auto_tags import queue, tagged  # noqa: F401
from test_tag_projection import projected, query  # noqa: F401

from pvi_core.kernel.types import PVIError
from services.worker.main import run_worker


def test_incremental_publication_receipt_survives_terminal_cancellation(projected, monkeypatch):
    case, _ = projected
    c, api, *_ = case
    before = api.get("/api/tags/projection-state").json()["projection_id"]
    original = c.tagging.on_publish

    def cancelled_after_commit(*args):
        assert original(*args)
        # Simulate cancellation after the atomic pointer commit, before run() records its result.
        raise PVIError("TASK_CANCELLED", "synthetic cancellation", 409)

    monkeypatch.setattr(c.tagging, "on_publish", cancelled_after_commit)
    run, _ = queue(case)
    run_worker(c, once=True)
    assert api.get("/api/tags/projection-state").json()["projection_id"] != before
    result = api.get("/api/tags/prediction-runs/" + run["run_id"]).json()
    assert result["state"] == "CANCELLED"
    assert result["search_updated"] is True
    assert query(api, "canonical:test_shape")["count"] == 1


def test_superseded_build_preserves_terminal_receipt_when_rebuild_blocked(projected, monkeypatch):
    case, concept = projected
    c, api, _, aid, *_ = case
    # Preserve legacy queued-job recovery coverage; explicit API rebuild now upgrades to format3.
    with c.store.write() as tx:
        build = c.tag_projection.rebuild(tx)
    post(
        api,
        "/api/tags/corrections",
        {
            "asset_id": aid,
            "target_key": {"concept_id": concept["concept_id"]},
            "action": "SUPPRESS_PREDICTION",
            "expected_target_revision": 0,
        },
    )

    def unavailable(tx):
        raise PVIError("TAG_ARTIFACT_INVALID", "synthetic damaged model", 409)

    monkeypatch.setattr(c.tag_projection, "rebuild", unavailable)
    run_worker(c, once=True)
    result = api.get("/api/jobs/" + build["job_id"]).json()
    assert result["state"] == "CANCELLED"
    assert result["error"]["code"] == "SUPERSEDED"
    assert result["checkpoint"]["rebuild"]["reason_code"] == "TAG_ARTIFACT_INVALID"
    assert api.get("/api/tags/projection-state").json()["current"] is False


def test_published_watermark_survives_blocked_followup(projected, monkeypatch):
    case, _ = projected
    c, api, *_ = case
    before = api.get("/api/tags/projection-state").json()["projection_id"]
    with c.store.write() as tx:
        build = c.tag_projection.rebuild(tx)
    original = c.tag_governance.publish

    def newer_prediction(tx, *args):
        version = original(tx, *args)
        c.store.bump(tx, "prediction")
        return version

    def unavailable(tx):
        raise PVIError("TAG_ARTIFACT_INVALID", "synthetic damaged model", 409)

    monkeypatch.setattr(c.tag_governance, "publish", newer_prediction)
    monkeypatch.setattr(c.tag_projection, "rebuild", unavailable)
    run_worker(c, once=True)
    result = api.get("/api/jobs/" + build["job_id"]).json()
    assert result["state"] == "SUCCEEDED"
    assert result["checkpoint"]["search_updated"] is True
    assert result["checkpoint"]["rebuild"]["projection_status"] == "BLOCKED"
    assert api.get("/api/tags/projection-state").json()["projection_id"] != before
    assert query(api, "canonical:test_shape")["count"] == 1
