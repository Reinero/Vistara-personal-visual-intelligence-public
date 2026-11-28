# ruff: noqa: F811
import pytest
from sqlalchemy import text
from test_annotations_api import grade, post
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import sealed  # noqa: F401
from test_sealed_collection import confirm, freeze, ready

from pvi_core.evaluation.sealed_collection import PlanAnnotations


@pytest.mark.parametrize(
    "column", ["source_revision", "cluster_revision", "label_cutoff_event_seq", "created_at"]
)
def test_snapshot_metadata_cannot_relabel_old_evidence_current(sealed, column):
    c, api, _, root, q, item = ready(sealed)
    confirm(api, root, q)
    saved = post(api, root + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    snap = freeze(api, root)
    post(api, root + f"/events/{saved['event_id']}/correct", grade(1, 0))
    revision = api.get(root).json()["project"]["annotation_revision"]
    with c.store.write() as tx:
        tx.connection.execute(
            text(f"UPDATE annotation_snapshots SET {column}=:r WHERE snapshot_id=:s"),
            {
                "r": revision
                if column == "source_revision"
                else "changed"
                if column == "created_at"
                else revision + 99,
                "s": snap["snapshot_id"],
            },
        )
    response = api.get(root + f"/snapshots/{snap['snapshot_id']}")
    assert response.status_code == 409
    overview = api.get(root)
    assert overview.status_code == 200
    assert overview.json()["snapshots"][0]["validity"] == "INVALID"
    assert overview.json()["project"]["progress"]["graded"] == 1


def test_query_confirmation_retracted_after_preview_blocks_commit(sealed, monkeypatch):
    _, api, _, root, q, item = ready(sealed)
    confirm(api, root, q)
    original = PlanAnnotations.verify_preview

    def interleave(self, *args, **kwargs):
        proof = original(self, *args, **kwargs)
        confirm(api, root, q, "RETRACT", 1)
        return proof

    monkeypatch.setattr(PlanAnnotations, "verify_preview", interleave)
    post(api, root + f"/items/{item['item_id']}/judgments", grade(0), status=409)
    assert api.get(root + f"/items/{item['item_id']}/history").json()["items"] == []
    assert api.get(root).json()["project"]["progress"]["unjudged"] == 1


@pytest.mark.parametrize("module", ["annotation", "compute"])
def test_saved_receipts_do_not_bypass_disabled_capability(sealed, module):
    c, api, _, root, q, item = ready(sealed)
    confirm(api, root, q)
    path = root + f"/items/{item['item_id']}/judgments"
    post(api, path, grade(0), "receipt", 201)
    if module == "annotation":
        c.annotations.enabled = False
    else:
        c.retrieval_plans.compute = False
    replay = api.post(path, json=grade(0), headers={"Idempotency-Key": "receipt"})
    resolved = api.post(
        "/api/operations/resolve", json={"method": "POST", "path": path, "idempotency_key": "receipt"}
    )
    assert replay.status_code == resolved.status_code == 503
    assert q["text"] not in replay.text + resolved.text
