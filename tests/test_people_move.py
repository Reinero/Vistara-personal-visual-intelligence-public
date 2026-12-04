import hashlib
import json
import os
from array import array

import pytest
from PIL import Image
from sqlalchemy import text

from pvi_core.kernel.types import PVIError
from services.api import local_file_moves
from services.worker.main import run_worker

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows verified file rename")


def test_named_group_moves_verified_assets_and_rolls_back(container, client, source, monkeypatch):
    Image.new("RGB", (28, 27), "red").save(source / "red.png")
    with container.store.write() as tx:
        library = container.assets.register(tx, str(source), "sample")
        container.workflows.queue(tx, library["library_id"], catalog_only=True)
    run_worker(container, once=True)
    with container.store.write() as tx:
        files = tx.connection.execute(
            text("SELECT file_id,asset_id,normalized_path FROM asset_files ORDER BY normalized_path")
        ).all()
        members = []
        for i, row in enumerate(files):
            face = row.asset_id + "-1"
            members.append(face)
            tx.connection.execute(text("INSERT INTO people_scans VALUES(:id,'sample')"), {"id": row.asset_id})
            tx.connection.execute(
                text("INSERT INTO people_faces VALUES(:p,:id,:a,'[0,0,4,4]',X'00',X'00')"),
                {"p": i, "id": face, "a": row.asset_id},
            )
        tx.connection.execute(
            text("UPDATE people_index SET distances=:d,tree='[[0,1,0.25,2]]',density='[-1,-1]'"),
            {"d": array("f", [0, 0.25, 0.25, 0]).tobytes()},
        )
        state = {"groups": {"saved": {"name": "第一组", "items": members}}, "skipped": []}
        tx.connection.execute(text("INSERT INTO people_edits VALUES(1,:s,0)"), {"s": json.dumps(state)})
    version = client.get("/api/people").json()["version"]
    selection = {
        "library_id": library["library_id"],
        "directory": "整理",
        "create": True,
        "group": "saved",
        "version": version,
    }
    base = "/api/people/move"
    preview = client.post(base + "/preview", json=selection)
    assert preview.status_code == 200, preview.text
    assert preview.json()["moves"] == 2 and not (source / "整理").exists()
    confirm = selection | {"preview": preview.json()["preview"]}
    real = local_file_moves.rename_verified
    attempts = 0

    def fail_second(api, handle, new, identity):
        nonlocal attempts
        if new.parent.name == "整理":
            attempts += 1
        if new.parent.name == "整理" and attempts == 2:
            raise PVIError("INJECTED_RENAME_FAILURE", "rollback fixture", 409)
        real(api, handle, new, identity)

    def commit(body, key):
        return client.post(base + "/confirm", json=body, headers={"Idempotency-Key": key})

    with monkeypatch.context() as patch:
        patch.setattr("services.api.local_file_moves.rename_verified", fail_second)
        assert commit(confirm, "group").json()["error"]["code"] == "INJECTED_RENAME_FAILURE"
    assert (source / "blue.png").exists() and (source / "red.png").exists()
    target = source / "整理"
    target.mkdir(exist_ok=True)
    (target / "blue.png").write_bytes(b"occupied")
    assert commit(confirm, "group").status_code == 409
    assert (target / "blue.png").read_bytes() == b"occupied"
    (target / "blue.png").unlink()
    selection.update(assets=[files[0].asset_id], create=False)
    preview = client.post(base + "/preview", json=selection).json()
    old_hash = hashlib.sha256((source / "blue.png").read_bytes()).hexdigest()
    confirm = selection | {"preview": preview["preview"]}
    moved = commit(confirm, "partial")
    assert moved.status_code == 200, moved.text
    assert moved.json()["moved"] == 1
    assert moved.json() == commit(confirm, "partial").json()
    assert not (source / "blue.png").exists() and (source / "red.png").exists()
    assert hashlib.sha256((target / "blue.png").read_bytes()).hexdigest() == old_hash
    assert client.get("/api/people").json()["groups"][0]["items"] == members
    with container.store.read() as tx:
        row = tx.connection.execute(
            text("SELECT asset_id,normalized_path FROM asset_files WHERE file_id=:f"), {"f": files[0].file_id}
        ).one()
        assert row.asset_id == files[0].asset_id
        assert row.normalized_path == os.path.normcase(str(target / "blue.png"))
    refreshed = client.post(base + "/preview", json=selection)
    assert refreshed.status_code == 200
    assert refreshed.json()["moves"] == 0
    assert commit(confirm, "stale-preview").json()["error"]["code"] == "MOVE_PREVIEW_STALE"
    sibling = source.parent / "other-collection"
    sibling.mkdir()
    with container.store.write() as tx:
        other = container.assets.register(tx, str(sibling), "other")
    selection.update(
        library_id=other["library_id"],
        directory="",
        assets=[files[1].asset_id],
        version=client.get("/api/people").json()["version"],
    )
    preview = client.post(base + "/preview", json=selection)
    assert preview.status_code == 200, preview.text
    result = commit(selection | {"preview": preview.json()["preview"]}, "across-collections")
    assert result.status_code == 200, result.text
    assert (sibling / "red.png").exists() and not (source / "red.png").exists()
    with container.store.read() as tx:
        row = tx.connection.execute(
            text("SELECT library_id,asset_id FROM asset_files WHERE file_id=:f"), {"f": files[1].file_id}
        ).one()
        assert tuple(row) == (other["library_id"], files[1].asset_id)
    assert client.get("/api/people").json()["groups"][0]["items"] == members
