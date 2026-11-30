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
    assert sync() is None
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
