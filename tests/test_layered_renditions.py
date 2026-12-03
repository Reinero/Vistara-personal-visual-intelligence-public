"""P0/P1 real jobs/files/API fixtures; generated images, never production originals."""

import hashlib
import json

import pytest
from PIL import Image
from test_browse_navigation import media, nav
from test_local_browse import browse, setup

from pvi_core.bootstrap.container import build
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.maintenance import backup, restore
from services.worker.main import run_worker


def prepare(api, item, name="fit2560", key="prepare"):
    r = api.post(
        "/api/browse/renditions",
        json={"ticket": item["media_ticket"], "recipe_id": name},
        headers={"Idempotency-Key": key},
    )
    assert r.status_code == 202, r.text
    return r.json()


def test_import_screen_cache_and_qualified_prepare(container, client, source):
    container.assets.files.limits.max_bytes = 1024 * 1024
    Image.new("RGBA", (1900, 1100), (90, 30, 200, 120)).save(source / "alpha.png")
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}
    setup(container, client, source)
    row = next(a for a in browse(client)["items"] if a["display_name"] == "alpha.png")
    item = nav(client, row["asset_id"])["current"]
    assert item["renditions"]["fit1600"]["state"] == "READY"
    assert item["renditions"]["fit1600"]["width"] == 1600
    assert media(client, item, "fit1600").status_code == 200
    assert item["renditions"]["fit2560"]["state"] == "MISSING"
    accepted = prepare(client, item)
    assert prepare(client, item) == accepted
    assert prepare(client, item, key="other-tab")["job_id"] == accepted["job_id"]
    run_worker(container, once=True)
    assert client.get("/api/jobs/" + accepted["job_id"]).json()["state"] == "SUCCEEDED"
    fresh = nav(client, row["asset_id"])["current"]
    assert fresh["renditions"]["fit2560"]["width"] == 1900  # no upsampling during generation
    assert media(client, fresh, "fit2560").status_code == 200
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()} == before


def test_cancel_retry_missing_cache_and_corrupt_repair(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    item = nav(client, aid)["current"]
    job = prepare(client, item)
    response = client.post(
        f"/api/jobs/{job['job_id']}/cancel", json={}, headers={"Idempotency-Key": "cancel"}
    )
    assert response.status_code == 200
    retry = client.post(f"/api/jobs/{job['job_id']}/retry", json={}, headers={"Idempotency-Key": "retry"})
    assert retry.status_code == 202, retry.text
    run_worker(container, once=True)
    ready = nav(client, aid)["current"]
    meta = ready["renditions"]["fit2560"]
    cache = container.assets.files.renditions.root
    target = cache / f"{meta['recipe_key']}-{meta['content_hash']}.bin"
    target.write_bytes(b"corrupt")
    assert media(client, ready, "fit2560").status_code == 409
    prepare(client, ready, key="repair")
    run_worker(container, once=True)
    assert media(client, nav(client, aid)["current"], "fit2560").status_code == 200
    target.unlink()
    assert nav(client, aid)["current"]["renditions"]["fit2560"]["state"] == "MISSING"


def test_frozen_copy_changes_never_generate_other_copy(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    job = prepare(client, nav(client, aid)["current"])
    (source / "blue.png").write_bytes(b"changed")
    run_worker(container, once=True)
    state = client.get("/api/jobs/" + job["job_id"]).json()
    assert state["state"] == "FAILED" and state["error"]["code"] == "ASSET_CONTENT_CHANGED"


def test_detail_uses_ready_cached_rendition_but_checks_original(container, client, source, monkeypatch):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    current = nav(client, aid)["current"]
    if current["renditions"]["fit1600"]["state"] != "READY":
        prepare(client, current, "fit1600")
        run_worker(container, once=True)
    current = nav(client, aid)["current"]
    expected = media(client, current, "fit1600")
    assert expected.status_code == 200

    from pvi_core.workflows import navigation
    monkeypatch.setattr(navigation, "raster_source", lambda *a, **k: pytest.fail("detail decoded its source again"))
    response = media(client, current, "detail")
    assert response.status_code == 200 and response.content == expected.content
    (source / "blue.png").write_bytes(b"changed")
    assert media(client, current, "detail").status_code == 409


def test_backup_manifest3_restores_jobs_but_not_disposable_cache(container, client, source, tmp_path):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    job = prepare(client, nav(client, aid)["current"])
    dest = tmp_path / "backup"
    backup(container.store, container.settings.data_dir, dest)
    manifest = json.loads((dest / "manifest.json").read_text())
    assert manifest["format_version"] == 3
    assert manifest["schema"]["required_formats"]["asset_rendition_job"] == [
        "asset-rendition-v1",
        "asset-rendition-backfill-v1",
    ]
    assert not any("renditions-cache" in ref for ref in manifest["files"])
    restored = tmp_path / "restored"
    restore(dest, restored)
    c = build(container.settings.model_copy(update={"data_dir": restored}))
    try:
        c.store.begin_epoch()
        run_worker(c, once=True)
        with c.store.read() as tx:
            assert c.jobs.get(tx, job["job_id"])["state"] == "SUCCEEDED"
    finally:
        c.store.engine.dispose()
    manifest["format_version"] = 1
    manifest["schema"] = SCHEMA_HEAD
    (dest / "manifest.json").write_text(json.dumps(manifest))
    rejected = tmp_path / "rejected"
    with pytest.raises(PVIError, match="预览任务"):
        restore(dest, rejected)
    assert not rejected.exists()


def test_batch_qualification_and_cache_quota_do_not_touch_originals(container, client, source):
    container.assets.files.renditions.cache_bytes = 1
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    r = client.post(
        "/api/browse/renditions/query",
        json={"origin": {"kind": "CATALOG", "filters": {}}, "asset_ids": [aid, "missing"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["unavailable_ids"] == ["missing"]
    item = r.json()["items"][0]
    assert item["renditions"]["fit1600"]["state"] == "MISSING"
    job = prepare(client, item, "fit1600")
    run_worker(container, once=True)
    state = client.get("/api/jobs/" + job["job_id"]).json()
    assert state["state"] == "FAILED" and state["error"]["code"] == "RENDITION_CACHE_FULL"
    assert media(client, item, "preview").status_code == 200
    assert container.store.schema_version() == SCHEMA_HEAD


def test_viewer_refresh_retains_explicit_original_but_grid_does_not(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    origin = {"kind": "CATALOG", "filters": {}}
    grid = client.post("/api/browse/renditions/query", json={"origin": origin, "asset_ids": [aid]})
    assert grid.status_code == 200, grid.text
    assert media(client, grid.json()["items"][0], "original").status_code == 403
    viewer = client.post(
        "/api/browse/renditions/query", json={"origin": origin, "asset_ids": [aid], "usage": "VIEWER"}
    )
    assert viewer.status_code == 200, viewer.text
    item = viewer.json()["items"][0]
    assert item["asset_id"] == aid
    assert media(client, item, "original").status_code == 200
    prepared = prepare(client, item, key="viewer-refresh")
    run_worker(container, once=True)
    assert client.get("/api/jobs/" + prepared["job_id"]).json()["state"] == "SUCCEEDED"
    refreshed = client.post(
        "/api/browse/renditions/query", json={"origin": origin, "asset_ids": [aid], "usage": "VIEWER"}
    )
    assert refreshed.status_code == 200, refreshed.text
    assert media(client, refreshed.json()["items"][0], "original").status_code == 200
    assert media(client, refreshed.json()["items"][0], "fit2560").status_code == 200
    # Viewer intent is single-item qualification, never an unrestricted original batch.
    rejected = client.post(
        "/api/browse/renditions/query",
        json={"origin": origin, "asset_ids": [aid, "other"], "usage": "VIEWER"},
    )
    assert rejected.status_code == 422
    outside = client.post(
        "/api/browse/renditions/query",
        json={
            "origin": {"kind": "CATALOG", "filters": {"min_width": 99999}},
            "asset_ids": [aid],
            "usage": "VIEWER",
        },
    )
    assert outside.status_code == 200 and outside.json()["items"] == []
