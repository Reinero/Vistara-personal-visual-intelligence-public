import pytest
from sqlalchemy import text
from test_local_browse import browse

from scripts.benchmark_fixed_selection import seed
from services.worker.main import run_worker


def test_large_explicit_selection_body_has_scoped_limit_and_freezes_all(container, client, tmp_path):
    seed(container, tmp_path, 10000, 0)
    page = browse(client)
    with container.store.read() as tx:
        ids = tx.connection.execute(text("SELECT asset_id FROM assets ORDER BY asset_id")).scalars().all()
    body = {
        "scope": "EXPLICIT_IDS",
        "query": {},
        "asset_ids": ids,
        "expected_store_id": page["store_id"],
        "expected_catalog_revision": page["catalog"],
        "expected_asset_user_revision": page["asset_user"],
    }
    response = client.post("/api/asset-selections", json=body, headers={"Idempotency-Key": "ten-thousand"})
    assert len(response.request.content) > 64 * 1024
    assert response.status_code == 202, response.text
    run_worker(container, once=True)
    ready = client.get("/api/asset-selections/" + response.json()["selection_id"]).json()
    assert ready["state"] == "READY" and ready["item_count"] == 10000


@pytest.mark.parametrize(
    "path,limit",
    [
        ("/api/asset-selections", 2 * 1024**2),
        ("/api/manual-albums/known/member-selection", 2 * 1024**2),
        ("/api/manual-albums", 64 * 1024),
        ("/api/manual-albums/known/rename", 64 * 1024),
        ("/api/manual-albums/known/member-selections/known/cancel", 64 * 1024),
    ],
)
def test_body_limits_do_not_expand_unrelated_routes(client, path, limit):
    response = client.post(
        path,
        content=b" " + b"x" * limit,
        headers={"Content-Type": "application/json", "Idempotency-Key": "large"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "REQUEST_TOO_LARGE"
