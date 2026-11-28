import json
import sqlite3

import pytest
from PIL import Image
from test_annotations_api import post
from test_fixed_selections import prepare
from test_local_browse import browse, setup

from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.maintenance import _validate_fixed_selections
from services.worker.main import run_worker


@pytest.mark.parametrize("damage", ["duplicate_file", "foreign_file", "foreign_library"])
def test_backup_rejects_cross_asset_file_anchor_at_same_revision(container, client, source, tmp_path, damage):
    Image.new("RGB", (25, 25), "red").save(source / "red.png")
    Image.new("RGB", (25, 25), "green").save(source / "green.png")
    setup(container, client, source)
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = post(client, "/api/libraries", {"root": str(other_root), "display_name": "other"}, status=201)
    page = browse(client)
    ids = [item["asset_id"] for item in page["items"][:2]]
    selection, _ = prepare(client, "EXPLICIT_IDS", ids=ids)
    run_worker(container, once=True)
    with sqlite3.connect(container.store.path) as db:
        trigger = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='immutable_selection_snapshot'"
        ).fetchone()[0]
        db.execute("DROP TRIGGER immutable_selection_snapshot")
        data = json.loads(db.execute("SELECT data_json FROM asset_selection_snapshots").fetchone()[0])
        assert len(data["items"]) == 2
        # Recalculate both hashes so referential checks, not checksum failure,
        # must reject a real but incorrectly owned frozen anchor.
        if damage == "foreign_library":
            data["items"][0]["library_id"] = other["library_id"]
        else:
            candidate = data["items"][1] if damage == "duplicate_file" else page["items"][2]
            data["items"][0]["file_id"] = candidate["file_id"]
            data["items"][0]["file_revision"] = candidate["file_revision"]
        digest = checksum(data)
        db.execute("UPDATE asset_selection_snapshots SET data_json=?,checksum=?", (canonical(data), digest))
        checkpoint = json.loads(
            db.execute("SELECT checkpoint_json FROM jobs WHERE job_id=?", (selection["job_id"],)).fetchone()[
                0
            ]
        )
        checkpoint["snapshot_checksum"] = digest
        db.execute(
            "UPDATE jobs SET checkpoint_json=? WHERE job_id=?", (json.dumps(checkpoint), selection["job_id"])
        )
        db.execute(trigger)
    with pytest.raises(PVIError) as exc:
        _validate_fixed_selections(container.store.path)
    assert exc.value.code == "BACKUP_CORRUPT"


def test_backup_preserves_historical_anchor_after_later_file_rebinding(container, client, source, tmp_path):
    Image.new("RGB", (25, 25), "red").save(source / "red.png")
    setup(container, client, source)
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = post(client, "/api/libraries", {"root": str(other_root), "display_name": "other"}, status=201)
    page = browse(client)
    selection, _ = prepare(client, "EXPLICIT_IDS", ids=[page["items"][0]["asset_id"]])
    run_worker(container, once=True)
    with sqlite3.connect(container.store.path) as db:
        before = db.execute("SELECT data_json,checksum FROM asset_selection_snapshots").fetchone()
        # Model a later registered file change. It cannot invalidate history;
        # snapshot eligibility already reports CONTENT_CHANGED to execution.
        db.execute(
            "UPDATE asset_files SET asset_id=?,library_id=?,revision=revision+1 WHERE file_id=?",
            (page["items"][1]["asset_id"], other["library_id"], page["items"][0]["file_id"]),
        )
    _validate_fixed_selections(container.store.path)
    with sqlite3.connect(container.store.path) as db:
        assert db.execute("SELECT data_json,checksum FROM asset_selection_snapshots").fetchone() == before
    items = client.get(f"/api/asset-selections/{selection['selection_id']}/items").json()["items"]
    assert items[0]["eligibility"] == "CONTENT_CHANGED"
