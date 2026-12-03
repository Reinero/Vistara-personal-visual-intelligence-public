# ruff: noqa: F811
import io
import os
from pathlib import Path
from threading import Event

import pytest
from PIL import Image
from sqlalchemy import text
from test_auto_tags import tagged  # noqa: F401
from test_browse_navigation import media, nav
from test_local_browse import browse, setup
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401

from pvi_core.jobs.public import COLLECTION_FOLLOWUP
from pvi_core.kernel.types import PVIError, uid
from pvi_core.workflows.collection_changes import pending_changes
from services.worker.main import run_worker


def post(api, route, body, status=200):
    reply = api.post(route, json=body, headers={"Idempotency-Key": uid()})
    assert reply.status_code == status, reply.text
    return reply.json()


def test_gif_media_preserves_frames_and_keeps_static_thumbnail(container, client, source):
    first = Image.new("RGB", (27, 31), "red")
    second = Image.new("RGB", first.size, "green")
    original = source / "moving.gif"
    first.save(original, save_all=True, append_images=[second], duration=[400, 700], loop=0)
    setup(container, client, source)
    asset = next(a for a in browse(client)["items"] if a["format"] == "GIF")["asset_id"]
    item = nav(client, asset)["current"]
    for variant in ("detail", "original"):
        result = media(client, item, variant)
        assert result.status_code == 200, result.text
        assert result.content == original.read_bytes()
        assert result.headers["content-type"] == "image/gif"
    with Image.open(io.BytesIO(media(client, item).content)) as thumb:
        assert getattr(thumb, "n_frames", 1) == 1


def test_metadata_sync_add_move_replace_and_remove_without_rescanning_unchanged(container, client, source, monkeypatch):
    library = setup(container, client, source)
    def sync():
        return pending_changes(container, library, Event())

    lid = library["library_id"]
    original = browse(client)["items"][0]
    old_source = source / "blue.png"
    moved = source / "moved.png"
    old_source.rename(moved)
    extra = source / "extra.png"
    Image.new("RGB", (22, 23), "red").save(extra)
    ignored = source / "notes.txt"
    ignored.write_text("nothing to ingest")
    inspected = []
    real = container.assets.inspect

    def inspect(path, *args, **kwargs):
        inspected.append(path.name)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(container.assets, "inspect", inspect)
    sync()
    run_worker(container, once=True)
    assert sorted(inspected) == ["extra.png", "moved.png"]
    after = browse(client)["items"]
    assert {a["display_name"]: a["asset_id"] for a in after}["moved.png"] == original["asset_id"]
    assert len(after) == 2
    status = client.get("/api/collections/sync-status").json()["items"][0]
    assert status["library_id"] == lid and status["state"] == "SUCCEEDED"
    assert status["succeeded"] == 2 and status["missing"] == 1
    assert status["failed"] == 0 and status["updated_at"]
    inspected.clear()
    Image.new("RGB", (24, 25), "pink").save(extra)
    run_id = next(a["asset_id"] for a in after if a["display_name"] == "extra.png")
    moved.unlink()
    sync()
    run_worker(container, once=True)
    assert inspected == ["extra.png"]
    final = browse(client)["items"]
    assert len(final) == 1 and final[0]["asset_id"] != run_id
    assert sync() is True
    assert inspected == ["extra.png"]
    with container.store.read() as tx:
        assert not container.jobs.busy(tx, lid)
        assert not container.jobs.active_kind(tx, COLLECTION_FOLLOWUP)

    # A temporarily disconnected root never makes all its files disappear.
    unavailable = source.with_name("temporarily-away")
    source.rename(unavailable)
    try:
        with pytest.raises(PVIError) as exc:
            sync()
        assert exc.value.code == "INVALID_LIBRARY_ROOT"
        assert len(browse(client)["items"]) == 1
    finally:
        unavailable.rename(source)


@pytest.mark.skipif(os.name != "nt", reason="Windows deny-share file handle")
def test_sync_retries_locked_original_after_access_returns(container, client, source):
    import ctypes
    from ctypes import wintypes

    library = setup(container, client, source)
    original = source / "locked.png"
    Image.new("RGB", (35, 36), "red").save(original)
    before = original.stat()
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = api.CreateFileW
    open_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    open_file.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = open_file(str(original), 0x80000000, 0, None, 3, 0, None)
    assert handle not in (0, wintypes.HANDLE(-1).value)
    try:
        pending_changes(container, library, Event())
        run_worker(container, once=True)
        with container.store.read() as tx:
            row = tx.connection.execute(text("""
                SELECT status,error_code FROM asset_files WHERE normalized_path LIKE '%locked.png'
            """)).one()
            assert tuple(row) == ("UNREADABLE", "ASSET_FILE_MISSING")
        pending_changes(container, library, Event())
        with container.store.read() as tx:
            assert not container.jobs.busy(tx, library["library_id"])
    finally:
        api.CloseHandle(handle)
    stamp = original.stat()
    assert (stamp.st_size, stamp.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    pending_changes(container, library, Event())
    run_worker(container, once=True)
    assert {row["display_name"] for row in browse(client)["items"]} == {"blue.png", "locked.png"}


@pytest.mark.skipif(os.name != "nt", reason="Windows non-replacing rename")
def test_simultaneous_thumbnail_for_same_digest_keeps_first_file(container, source, monkeypatch):
    from pvi_core.assets.adapters import files

    real_rename = os.rename
    published = []

    def racing_publish(temp, destination):
        destination.write_bytes(temp.read_bytes())
        published.append(destination)
        with destination.open("rb"):
            real_rename(temp, destination)

    monkeypatch.setattr(files.os, "rename", racing_publish)
    info = container.assets.inspect(source / "blue.png", source, warm_display=False, defer_thumbnail=True)
    assert len(published) == 1
    assert container.assets.files.thumbnail(info.thumbnail_ref) == published[0].read_bytes()


@pytest.mark.skipif(os.name != "nt", reason="Windows handle delete")
def test_delete_targets_only_selected_copy_and_replays(container, client, source):
    path = source / "blue.png"
    other = source / "copy.png"
    other.write_bytes(path.read_bytes())
    setup(container, client, source)
    asset = browse(client)["items"][0]["asset_id"]
    route = f"/api/assets/{asset}"
    copies = client.get(route + "/file-actions").json()["files"]
    chosen = next(row for row in copies if Path(row["path"]).name == path.name)
    request = {k: chosen[k] for k in ("file_id", "revision", "identity")} | {"permanent": True}
    post(client, route + "/delete-file", request | {"permanent": False}, 422)
    post(client, route + "/delete-file", request | {"revision": chosen["revision"] + 1}, 409)
    assert path.exists() and other.exists()
    key = {"Idempotency-Key": uid()}
    reply = client.post(route + "/delete-file", json=request, headers=key)
    assert reply.status_code == 200, reply.text
    assert reply.json()["available"] and not path.exists() and other.exists()
    assert client.post(route + "/delete-file", json=request, headers=key).json() == reply.json()
    assert browse(client)["items"][0]["asset_id"] == asset


def test_opt_in_dispatches_initial_and_incremental_after_ingest(dual, tmp_path, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    checked = []
    import services.worker.people_scan as people_scan

    def finish_people(container, job, stopping):
        with container.store.write() as tx:
            for asset in job["payload"]["assets"]:
                tx.connection.execute(text("INSERT INTO people_scans VALUES(:a,:j)"),
                                      {"a": asset, "j": job["job_id"]})
                checked.append(asset)
            container.jobs.finish(tx, job["job_id"], job["lease_token"], "SUCCEEDED")

    monkeypatch.setattr(people_scan, "run", finish_people)
    root = tmp_path / "automation"
    root.mkdir()
    Image.new("RGB", (20, 19), "red").save(root / "first.png")
    body = {"action": "add", "root": str(root), "auto_tags": True, "auto_people": True}
    preview = api.post("/api/collections/lifecycle/preview", json=body).json()
    receipt = post(api, "/api/collections/lifecycle/confirm", body | {"preview": preview["preview"]})
    lid = receipt["library_id"]
    drain(c)
    library = next(row for row in api.get("/api/libraries").json()["items"] if row["library_id"] == lid)
    assert library["auto_tags"] and library["auto_people"]
    first = browse(api, library_ids=[lid])["items"][0]["asset_id"]
    assert checked == [first]
    def coverage():
        items = api.get("/api/collections/scan-coverage").json()["items"]
        return next(item for item in items if item["library_id"] == lid)

    assert coverage()["tags_completed"] == coverage()["people_completed"] == 1
    Image.new("RGB", (21, 19), "yellow").save(root / "second.png")
    pending_changes(c, library, Event())
    drain(c)
    assert coverage()["tags_completed"] == coverage()["people_completed"] == 2
    assert len(checked) == len(set(checked)) == 2

    post(api, f"/api/collections/{lid}/automation", {
        "expected_revision": library["revision"], "auto_tags": False, "auto_people": False,
    })
    Image.new("RGB", (19, 19), "green").save(root / "third.png")
    pending_changes(c, library, Event())
    drain(c)
    assert coverage()["total"] == 3
    assert coverage()["tags_completed"] == coverage()["people_completed"] == 2


def test_automatic_predictions_coalesce_across_collections_and_models(dual, tmp_path, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.read() as tx:
        before = tx.connection.execute(text("SELECT count(*) FROM tag_source_builds")).scalar_one()

    def synchronous_publish(*args):
        pytest.fail("automatic prediction started an inline publication")

    monkeypatch.setattr(c.tagging, "on_publish", synchronous_publish)
    libraries = []
    for n in range(2):
        root = tmp_path / f"automatic-delta-{n}"
        root.mkdir()
        for i in range(3):
            Image.new("RGB", (20 + i, 19), (i, n, 90)).save(root / f"{i}.png")
        body = {"action": "add", "root": str(root), "auto_tags": True}
        preview = api.post("/api/collections/lifecycle/preview", json=body).json()
        receipt = post(api, "/api/collections/lifecycle/confirm", body | {"preview": preview["preview"]})
        libraries.append(receipt["library_id"])
    drain(c)
    with c.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM tag_source_builds")).scalar_one() == before + 1
        assert tx.connection.execute(text(
            "SELECT value FROM app_state WHERE name='automatic-tag-publication'"
        )).scalar() is None
        assert tx.connection.execute(text(
            "SELECT count(*) FROM jobs WHERE json_extract(payload_json,'$.purpose')='collection_tag_publication'"
        )).scalar_one() == 1
    coverage = api.get("/api/collections/scan-coverage").json()["items"]
    assert [item["tags_completed"] for item in coverage if item["library_id"] in libraries] == [3, 3]
    search = api.post("/api/browse/home?explanations=false", json={
        "filters": {"library_ids": libraries}, "filter_query": "raw_tag:test_shape",
        "query_schema_version": 3, "prediction_scope": {"selection": "ALL_ACTIVE", "support": "ANY", "source_ids": []},
    })
    assert search.status_code == 200, search.text
    assert search.json()["total_count"] == 6


def test_cancelled_automatic_publication_keeps_results_and_resumes(dual, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pvi_core.workflows import tag_publication_pending as deferred

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.read() as tx:
        before = c.tags.sources.pointer(tx)["projection_id"]
    root = tmp_path / "after-cancellation"
    root.mkdir()
    Image.new("RGB", (21, 27), "magenta").save(root / "new.png")
    body = {"action": "add", "root": str(root), "auto_tags": True}
    preview = api.post("/api/collections/lifecycle/preview", json=body).json()
    receipt = post(api, "/api/collections/lifecycle/confirm", body | {"preview": preview["preview"]})
    original = c.source_sets.pub.commit

    def interrupt(*args, **kwargs):
        raise PVIError("TASK_CANCELLED", "publication interrupted", 409)

    monkeypatch.setattr(c.source_sets.pub, "commit", interrupt)
    drain(c)
    with c.store.read() as tx:
        pending = deferred.read_pending(tx)
        assert pending and pending["count"] == 2
        assert c.tags.sources.pointer(tx)["projection_id"] == before
        assert c.jobs.get(tx, pending["publication_job_id"])["state"] == "CANCELLED"
        prediction_count = tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar_one()
    assert api.get("/api/system/activity").json()["tag_index"]["pending"] == {
        "changes": 2, "assets": 1, "state": "CANCELLED",
    }
    from pvi_core.platform.adapters.database import Database
    from pvi_core.platform.adapters.maintenance import backup, restore

    backup(c.store, c.settings.data_dir, tmp_path / "pending-backup")
    restore(tmp_path / "pending-backup", tmp_path / "restored-queue")
    restored = Database(tmp_path / "restored-queue")
    try:
        with restored.read() as tx:
            assert deferred.read_pending(tx) == pending
    finally:
        restored.engine.dispose()
    monkeypatch.setattr(c.source_sets.pub, "commit", original)
    monkeypatch.setattr(deferred, "time", SimpleNamespace(time=lambda: pending["last_attempt"] + 31))
    run_worker(c, once=True)
    with c.store.read() as tx:
        assert c.tags.sources.pointer(tx)["projection_id"] != before
        assert deferred.read_pending(tx) is None
        assert tx.connection.execute(text("SELECT count(*) FROM tag_prediction_runs")).scalar_one() == prediction_count
    coverage = api.get("/api/collections/scan-coverage").json()["items"]
    assert next(item for item in coverage if item["library_id"] == receipt["library_id"])["tags_completed"] == 1
    assert api.get("/api/system/activity").json()["tag_index"]["pending"] is None


def test_publication_acknowledgement_preserves_a_later_prediction(dual):
    from pvi_core.workflows import tag_publication_pending as deferred

    c, *_ = dual
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        pointer = c.tags.sources.pointer(tx)
        context = {key: pointer[key] for key in ("source_set_id", "activation_revision")}
        first = c.store.bump(tx, "prediction")
        deferred.record_pending(tx, {"publication_context": context}, first, asset_ids=["same-image"])
        pending = deferred.read_pending(tx)
        pending.update(queued_revision=first, queued_count=1, publication_job_id="test")
        deferred.save_pending(tx, pending)
        second = c.store.bump(tx, "prediction")
        deferred.record_pending(tx, {"publication_context": context}, second, asset_ids=["same-image"])
        assert deferred.pending_asset_count(tx, deferred.read_pending(tx)) == 1
        deferred.acknowledge(tx, {**context, "prediction_revision": first})
        queued = deferred.read_pending(tx)
        assert queued["revision"] == second and queued["count"] == 1
        assert "publication_job_id" not in queued
        assert deferred.pending_asset_count(tx, queued) == 1
        deferred.acknowledge(tx, {**context, "prediction_revision": second})
        assert not deferred.read_pending(tx)


def test_old_automatic_build_resumes_saved_prediction_without_inline_publish(dual, tmp_path, monkeypatch):
    import json
    from threading import Event

    from pvi_core.kernel.tag_types import canonical, checksum
    from pvi_core.kernel.types import PVIError, now
    from pvi_core.taxonomy.source_input_artifact import prepare
    from pvi_core.workflows.tag_publication_pending import pending_asset_count, read_pending

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    root = tmp_path / "old-automatic"
    root.mkdir()
    for i in range(3):
        Image.new("RGB", (25 + i, 21), (10, i, 90)).save(root / f"{i}.png")
    body = {"action": "add", "root": str(root), "auto_tags": True}
    preview = api.post("/api/collections/lifecycle/preview", json=body).json()
    receipt = post(api, "/api/collections/lifecycle/confirm", body | {"preview": preview["preview"]})
    run_worker(c, once=True)
    run_worker(c, once=True)
    old = c.jobs.claim("old-worker")
    assert old["kind"] == "workflows.tags.predict"
    job_id, token, run_id = old["job_id"], old["lease_token"], old["payload"]["run_id"]
    with c.store.write() as tx:
        manifest, = tx.connection.execute(text(
            "SELECT manifest_json FROM tag_prediction_runs WHERE run_id=:run"
        ), {"run": run_id}).one()
        frozen = json.loads(manifest)
        frozen.pop("publish_after_batch")
        tx.connection.execute(text(
            "UPDATE tag_prediction_runs SET manifest_json=:manifest,checksum=:digest WHERE run_id=:run"
        ), {"manifest": canonical(frozen), "digest": checksum(frozen), "run": run_id})
        first = frozen["assets"][0]
        tagger = c.taggers.manifest(tx, frozen["fingerprint"])
        output = c.taggers.save(tx, c.taggers.prepare_output(first, frozen["fingerprint"], tagger, [0.2, 0.9]))
        c.tags.assignment(tx, frozen["profile_id"], first["asset_id"], "READY",
                          prediction_id=output["prediction_id"])
        c.store.bump(tx, "prediction")
        c.jobs.item(tx, job_id, token, first["asset_id"], "SUCCEEDED", asset_id=first["asset_id"])
        snapshot = c.source_sets.freeze(tx, frozen["publication_context"]["source_set_id"])
        payload, digest, pages, artifact = prepare(c.taggers.root, snapshot)
        bid = uid()
        c.source_sets.pub.add_build(tx, {
            "build_id": bid, "job_id": job_id, "input_json": payload, "checksum": digest,
            "chunks_json": "[]", "state": "RUNNING", "projection_id": None, "created_at": now(),
            "input_artifact": artifact,
        }, pages)
        c.jobs.checkpoint(tx, job_id, token, {
            "stage": "BUILD", "processed": 286, "total": 26209,
            "prediction_progress": {"processed": 1, "total": 3, "succeeded": 1, "failed": 0},
        })
        tx.connection.execute(text("UPDATE jobs SET lease_until=0 WHERE job_id=:job"), {"job": job_id})

    def no_inline(*args):
        pytest.fail("legacy automatic job started inline publication")

    monkeypatch.setattr(c.tagging, "on_publish", no_inline)
    resumed = c.jobs.claim("new-worker")
    assert resumed["job_id"] == job_id

    def lose_lease(*args):
        raise PVIError("LEASE_LOST", "interrupted after adoption", 409)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(c.taggers, "validated_output", lose_lease)
        with pytest.raises(PVIError, match="interrupted after adoption"):
            c.tagging.run(resumed, Event())
    with c.store.write() as tx:
        pending = read_pending(tx)
        assert pending and pending_asset_count(tx, pending) == 1
        assert c.jobs.get(tx, job_id)["checkpoint"]["processed"] == 1
        tx.connection.execute(text("UPDATE jobs SET lease_until=0 WHERE job_id=:job"), {"job": job_id})
    resumed = c.jobs.claim("replacement-worker")
    assert resumed["job_id"] == job_id
    c.tagging.run(resumed, Event())
    with c.store.read() as tx:
        result = c.jobs.get(tx, job_id)
        assert result["checkpoint"]["legacy_automatic_continued"]
        assert result["checkpoint"]["succeeded"] == 3
        assert c.source_sets.pub.build(tx, bid)["state"] == "SUPERSEDED"
        predictions = c.tags.assignment_records(tx, frozen["profile_id"])
        recovered = next(row for row in predictions if row["asset_id"] == first["asset_id"])
        assert recovered["prediction_id"] == output["prediction_id"]
    drain(c)
    search = api.post("/api/browse/home?explanations=false", json={
        "filters": {"library_ids": [receipt["library_id"]]}, "filter_query": "raw_tag:test_shape",
        "query_schema_version": 3, "prediction_scope": {"selection": "ALL_ACTIVE", "support": "ANY", "source_ids": []},
    })
    assert search.status_code == 200 and search.json()["total_count"] == 3, search.text


def test_unchanged_published_segments_reuse_index_without_loading_rows(dual, monkeypatch):
    from threading import Event

    from pvi_core.workflows import source_sets
    from pvi_core.workflows.browse_tag_masks import PublishedMasks, published_index
    from pvi_core.workflows.tag_publication_pending import PURPOSE

    c, *_ = dual
    predict(dual)
    activate(dual)
    monkeypatch.setattr(source_sets, "STABLE_CHUNK_MIN_ASSETS", 1)

    def publish():
        prepared = c.source_sets.prepare_rebuild(omit_unprocessed=True)
        with c.store.write() as tx:
            result = c.source_sets.accept_activation(tx, prepared, purpose=PURPOSE)
        claimed = c.jobs.claim("exact-segment-test")
        assert claimed["job_id"] == result["job_id"]
        c.source_sets.run(claimed, Event())
        with c.store.read() as tx:
            job = c.jobs.get(tx, result["job_id"])
            assert job["state"] == "SUCCEEDED"
            return job["checkpoint"]

    publish()
    with c.store.read() as tx:
        first = published_index(c.tag_governance, tx, c.tag_governance.projection(tx, paged=True))
        assert first.built_segments > 0
    with c.store.write() as tx:
        c.store.bump(tx, "prediction")
    cp = publish()
    assert cp["prediction_artifacts_checked"] == 0
    assert cp["directory_reused_chunks"] == cp["chunks"] > 0
    with c.store.read() as tx:
        view = c.tag_governance.projection(tx, paged=True)
        delta = published_index(c.tag_governance, tx, view)
        oracle = PublishedMasks(view)
        assert delta.built_segments == 0 and delta.reused_segments == cp["chunks"]
        assert delta.positions == oracle.positions
        assert delta.base.masks("raw_tag", "test_shape", "EFFECTIVE") == oracle.base.masks(
            "raw_tag", "test_shape", "EFFECTIVE"
        )
        sources = list(delta.view["source_views"])
        assert delta.label_order_keys(sources) == oracle.label_order_keys(sources)
        assert delta.label_presence({"support": "ANY"}, sources, "EFFECTIVE") == oracle.label_presence(
            {"support": "ANY"}, sources, "EFFECTIVE"
        )
        assert {key: dict(masks.items()) for key, masks in delta.observed.items()} == {
            key: dict(masks.items()) for key, masks in oracle.observed.items()
        }
