from concurrent.futures import ThreadPoolExecutor

from services.worker.main import run_worker


def test_auth_origin_validation_and_idempotency(client, source):
    assert client.get("/api/health", headers={"Authorization": ""}).status_code == 200
    assert client.get("/api/assets", headers={"Authorization": ""}).status_code == 401
    assert client.get("/api/assets", headers={"Origin": "https://example.com"}).status_code == 403
    body = {"root": str(source), "display_name": "library"}
    first = client.post("/api/libraries", json=body, headers={"Idempotency-Key": "same"})
    assert first.status_code == 201
    assert (
        client.post("/api/libraries", json=body, headers={"Idempotency-Key": "same"}).json() == first.json()
    )
    assert (
        client.post(
            "/api/libraries", json={**body, "display_name": "other"}, headers={"Idempotency-Key": "same"}
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/libraries", json={**body, "unknown": True}, headers={"Idempotency-Key": "bad"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/libraries",
            content='{"root":"a","root":"b"}',
            headers={"Content-Type": "application/json", "Idempotency-Key": "dup"},
        ).status_code
        == 400
    )


def test_real_scan_thumbnail_and_changed_cursor(client, container, source):
    from PIL import Image

    Image.new("RGB", (50, 60), "red").save(source / "second.png")
    library = client.post(
        "/api/libraries",
        json={"root": str(source), "display_name": "test"},
        headers={"Idempotency-Key": "lib"},
    ).json()
    response = client.post(
        "/api/libraries/scan", json={"library_id": library["library_id"]}, headers={"Idempotency-Key": "scan"}
    )
    assert response.status_code == 202
    run_worker(container, once=True)
    page = client.get("/api/assets?limit=1").json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    aid = page["items"][0]["asset_id"]
    assert client.get(f"/api/assets/{aid}/thumbnail").headers["content-type"] == "image/png"
    assert client.get(f"/api/assets/{aid}/content").status_code == 200
    assert client.get(f"/api/assets/{aid}/thumbnail", headers={"Authorization": ""}).status_code == 401
    with container.store.write() as tx:
        container.store.bump(tx)
    assert client.get("/api/assets", params={"cursor": page["next_cursor"]}).status_code == 409
    assert (
        client.post("/api/search/visual", json={"text": "blue"}).json()["error"]["code"]
        == "ENCODER_NOT_READY"
    )


def test_concurrent_receipt_is_one_transaction(container):
    count = []

    def write(_):
        return container.store.mutate(
            "POST", "/test", "same", {"x": 1}, lambda tx: (201, count.append(1) or {"saved": 1})
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(write, range(4))) == [(201, {"saved": 1})] * 4
    assert len(count) == 1
    assert container.store.resolve("POST", "/test", "same")["state"] == "FOUND"


def test_receipt_resolver_rejects_unknown_routes_and_cursor(client):
    result = client.post(
        "/api/operations/resolve",
        json={"method": "POST", "path": "/api/no-such-operation", "idempotency_key": "x"},
    )
    assert result.status_code == 400
    assert client.get("/api/assets?cursor=invalid").status_code == 400
