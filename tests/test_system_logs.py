def test_system_logs_exposes_job_failures_and_filters(container, client, source):
    with container.store.write() as tx:
        library = container.assets.register(tx, str(source), "System logs fixture")
        job = container.workflows.queue(tx, library["library_id"], catalog_only=True)
        container.store.audit(tx, "people.edit", "person", {"private_note": "redact this"})
    claimed = container.jobs.claim("test")
    identity, lease = job["job_id"], claimed["lease_token"]
    with container.store.write() as tx:
        container.jobs.item(tx, identity, lease, "hidden/path.png", "FAILED", "PIXEL_LIMIT_EXCEEDED")
        container.jobs.finish(tx, identity, lease, "PARTIAL")

    result = client.get("/api/system/logs?module=library&level=WARNING")
    assert result.status_code == 200
    rows = result.json()["items"]
    assert len(rows) == 1 and rows[0]["level"] == "WARNING"
    assert rows[0]["errors"][0]["code"] == "PIXEL_LIMIT_EXCEEDED"
    assert "hidden/path.png" not in result.text
    ordinary = client.get("/api/system/logs?module=people&level=INFO")
    assert ordinary.json()["items"][0]["action"] == "people.edit"
    assert "redact this" not in ordinary.text
    first = client.get("/api/system/logs?limit=1").json()
    second = client.get("/api/system/logs", params={"limit": 1, "before": first["next"]}).json()
    assert first["items"] != second["items"]
