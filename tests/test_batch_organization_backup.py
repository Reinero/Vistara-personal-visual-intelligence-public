"""Synthetic schema/backup boundary tests, independent of frontend scheduling."""

import json
import sqlite3

import pytest
from sqlalchemy import text
from test_fixed_selections import prepare
from test_local_browse import setup

from pvi_core.bootstrap.container import maintenance
from pvi_core.kernel.batch_organization import KIND, validate_attempt, validate_command, validate_item
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError, now
from pvi_core.platform.adapters.batch_backup import validate_organization_batches
from services.worker.main import run_worker


def seeded_batch(c, api, source, *, success=False):
    setup(c, api, source)
    selection, _ = prepare(api)
    run_worker(c, once=True)
    command = {"operation": "SET_FAVORITE", "favorite": True, "note": None}
    with c.store.write() as tx:
        sid = selection["selection_id"]
        snap = tx.connection.execute(
            text("SELECT data_json,checksum FROM asset_selection_snapshots WHERE selection_id=:s"), {"s": sid}
        ).first()
        item = json.loads(snap[0])["items"][0]
        job = c.jobs._submit_kind(tx, KIND, {"batch_id": "batch", "attempt_id": "attempt"})
        tx.connection.execute(
            text("INSERT INTO organization_batches VALUES('batch',:s,:d,:h,1,0,:t)"),
            {"s": sid, "d": canonical(command), "h": checksum(command), "t": now()},
        )
        tx.connection.execute(
            text("INSERT INTO asset_selection_usage VALUES(:s,'assets.organization','batch',:h,:sh,2,:t)"),
            {"s": sid, "h": checksum(command), "sh": snap[1], "t": now()},
        )
        tx.connection.execute(
            text("UPDATE asset_selections SET revision=revision+1 WHERE selection_id=:s"), {"s": sid}
        )
        data = {
            "format_version": 1,
            "attempt_id": "attempt",
            "batch_id": "batch",
            "mode": "APPLY",
            "targets": [{"ordinal": 0, "asset_id": item["asset_id"], "apply_event_id": None}],
        }
        tx.connection.execute(
            text("INSERT INTO organization_attempts VALUES('attempt','batch',1,'APPLY',NULL,:j,:d,:h,:t)"),
            {"j": job["job_id"], "d": canonical(data), "h": checksum(data), "t": now()},
        )
        if success:
            event = c.assets.organize(tx, item["asset_id"], expected=0, favorite=True, note="")
            result = {
                "format_version": 1,
                "attempt_id": "attempt",
                "batch_id": "batch",
                "asset_id": item["asset_id"],
                "mode": "APPLY",
                "outcome": "SUCCESS",
                "reason_code": None,
                "event_id": event["event_id"],
                "created_at": now(),
            }
            tx.connection.execute(
                text(
                    "INSERT INTO organization_batch_items VALUES('attempt',:a,'batch','APPLY','SUCCESS',:e,:d,:h)"
                ),
                {
                    "a": item["asset_id"],
                    "e": event["event_id"],
                    "d": canonical(result),
                    "h": checksum(result),
                },
            )
            tx.connection.execute(
                text("UPDATE jobs SET state='SUCCEEDED',checkpoint_json=:p WHERE job_id=:j"),
                {"j": job["job_id"], "p": json.dumps({"stage": "APPLY", "processed": 1, "total": 1})},
            )
    return selection


@pytest.mark.parametrize("success", [False, True])
def test_batch_pending_and_successful_backup_restore(container, client, source, tmp_path, success):
    seeded_batch(container, client, source, success=success)
    backup = tmp_path / "backup"
    maintenance().backup(container.store, container.settings.data_dir, backup)
    maintenance().restore(backup, tmp_path / "restored")
    validate_organization_batches(tmp_path / "restored" / "db" / "pvi.sqlite3")


@pytest.mark.parametrize(
    "damage",
    [
        "usage",
        "command",
        "target",
        "event",
        "orphan_job",
        "old_marker",
        "trigger",
        "index",
        "checkpoint",
        "accepted_cancel",
        "accepted_revision",
    ],
)
def test_batch_backup_rejects_broken_graph(container, client, source, damage):
    seeded_batch(container, client, source, success=True)
    with sqlite3.connect(container.store.path) as db:
        if damage == "usage":
            db.execute("DROP TRIGGER immutable_asset_selection_usage")
            db.execute("UPDATE asset_selection_usage SET snapshot_checksum='wrong'")
            db.execute(
                "CREATE TRIGGER immutable_asset_selection_usage BEFORE UPDATE ON asset_selection_usage BEGIN SELECT RAISE(ABORT,'immutable organization record'); END"
            )
        elif damage == "command":
            db.execute("DROP TRIGGER immutable_organization_command")
            command = {"operation": "SET_FAVORITE", "favorite": False, "note": None}
            db.execute(
                "UPDATE organization_batches SET command_json=?,command_checksum=?",
                (canonical(command), checksum(command)),
            )
            db.execute("DROP TRIGGER immutable_asset_selection_usage")
            db.execute("UPDATE asset_selection_usage SET command_checksum=?", (checksum(command),))
            db.execute(
                "CREATE TRIGGER immutable_organization_command BEFORE UPDATE OF batch_id,selection_id,command_json,command_checksum,created_at ON organization_batches BEGIN SELECT RAISE(ABORT,'immutable organization command'); END"
            )
            db.execute(
                "CREATE TRIGGER immutable_asset_selection_usage BEFORE UPDATE ON asset_selection_usage BEGIN SELECT RAISE(ABORT,'immutable organization record'); END"
            )
        elif damage == "target":
            db.execute("DROP TRIGGER immutable_organization_attempts")
            data = json.loads(db.execute("SELECT data_json FROM organization_attempts").fetchone()[0])
            data["targets"][0]["ordinal"] = 1
            db.execute(
                "UPDATE organization_attempts SET data_json=?,checksum=?", (canonical(data), checksum(data))
            )
            db.execute(
                "CREATE TRIGGER immutable_organization_attempts BEFORE UPDATE ON organization_attempts BEGIN SELECT RAISE(ABORT,'immutable organization record'); END"
            )
        elif damage == "event":
            db.execute("DROP TRIGGER immutable_organization_batch_items")
            data = json.loads(db.execute("SELECT data_json FROM organization_batch_items").fetchone()[0])
            data["event_id"] = "missing-event"
            db.execute(
                "UPDATE organization_batch_items SET event_id=?,data_json=?,checksum=?",
                (data["event_id"], canonical(data), checksum(data)),
            )
            db.execute(
                "CREATE TRIGGER immutable_organization_batch_items BEFORE UPDATE ON organization_batch_items BEGIN SELECT RAISE(ABORT,'immutable organization record'); END"
            )
        elif damage == "orphan_job":
            db.execute("UPDATE jobs SET payload_json='{}' WHERE kind=?", (KIND,))
        elif damage == "accepted_cancel":
            db.execute("UPDATE asset_selections SET cancel_requested=1")
        elif damage == "accepted_revision":
            db.execute("UPDATE asset_selections SET revision=revision+1")
        elif damage == "checkpoint":
            db.execute("UPDATE jobs SET checkpoint_json='[]' WHERE kind=?", (KIND,))
        elif damage == "old_marker":
            db.execute("UPDATE alembic_version SET version_num='0022_fixed_selections'")
        elif damage == "trigger":
            db.execute("DROP TRIGGER keep_organization_batch_items")
        else:
            db.execute("DROP INDEX one_organization_success")
    with pytest.raises(PVIError) as exc:
        validate_organization_batches(container.store.path)
    assert exc.value.code == "BACKUP_CORRUPT"


@pytest.mark.parametrize("reader", [validate_command, validate_attempt, validate_item])
@pytest.mark.parametrize("value", [None, [], {}, {"format_version": True}])
def test_batch_format_validators_reject_malformed_shapes(reader, value):
    with pytest.raises(PVIError) as exc:
        reader(value)
    assert exc.value.code == "ORGANIZATION_BATCH_CORRUPT"


def test_schema22_upgrade_preserves_existing_snapshot_and_facts(container, client, source, tmp_path):
    from pvi_core.platform.adapters.database import Database

    setup(container, client, source)
    selection, _ = prepare(client)
    run_worker(container, once=True)
    from execution_recipe_fixtures import revert_fixture_prediction_table

    revert_fixture_prediction_table(container.store)
    with container.store.write() as tx:
        original = tx.connection.execute(
            text("SELECT data_json,checksum FROM asset_selection_snapshots")
        ).first()
        for table in (
            "manual_member_results",
        "manual_member_attempts",
        "manual_member_batches",
        "manual_album_members",
        "manual_album_events",
        "manual_albums",
        "organization_batch_items",
            "asset_selection_usage",
            "organization_attempts",
            "organization_batches",
        ):
            assert tx.connection.execute(text("SELECT count(*) FROM " + table)).scalar_one() == 0
            tx.connection.execute(text("DROP TABLE " + table))
        tx.connection.execute(text("UPDATE alembic_version SET version_num='0022_fixed_selections'"))
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "old22")
    maintenance().restore(tmp_path / "old22", tmp_path / "new23")
    db = Database(tmp_path / "new23")
    db.initialize()
    try:
        with db.read() as tx:
            assert tuple(
                tx.connection.execute(
                    text("SELECT data_json,checksum FROM asset_selection_snapshots")
                ).first()
            ) == tuple(original)
            assert tx.connection.execute(text("SELECT count(*) FROM organization_batches")).scalar_one() == 0
        validate_organization_batches(db.path)
    finally:
        db.engine.dispose()


def test_live_batch_apply_cancel_retry_undo_graph_is_backup_compatible(container, client, source, tmp_path):
    from test_annotations_api import post

    setup(container, client, source)
    selection, _ = prepare(client)
    run_worker(container, once=True)
    ready = client.get("/api/asset-selections/" + selection["selection_id"]).json()
    batch = post(
        client,
        "/api/organization-batches",
        {
            "batch_schema_version": 1,
            "selection_id": selection["selection_id"],
            "snapshot_checksum": ready["snapshot_checksum"],
            "expected_selection_revision": ready["revision"],
            "command": {"operation": "SET_FAVORITE", "favorite": True},
        },
        status=202,
    )
    route = "/api/organization-batches/" + batch["batch_id"]

    def control(action):
        current = client.get(route).json()
        return post(
            client,
            route + "/" + action,
            {"expected_revision": current["revision"], "expected_attempt_id": current["latest_attempt_id"]},
        )

    control("cancel")
    control("retry")
    run_worker(container, once=True)
    control("undo")
    control("cancel")
    control("retry")
    run_worker(container, once=True)
    current = client.get(route).json()
    assert current["phase"] == "UNDO" and current["state"] == "SUCCEEDED"
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "chain-backup")
    maintenance().restore(tmp_path / "chain-backup", tmp_path / "chain-restored")


def test_backup_rejects_false_no_change_against_frozen_user_facts(container, client, source):
    seeded_batch(container, client, source, success=True)
    with sqlite3.connect(container.store.path) as db:
        db.execute("DROP TRIGGER immutable_organization_batch_items")
        data = json.loads(db.execute("SELECT data_json FROM organization_batch_items").fetchone()[0])
        data["outcome"], data["event_id"] = "NO_CHANGE", None
        db.execute(
            "UPDATE organization_batch_items SET outcome='NO_CHANGE',event_id=NULL,data_json=?,checksum=?",
            (canonical(data), checksum(data)),
        )
        db.execute(
            "CREATE TRIGGER immutable_organization_batch_items BEFORE UPDATE ON organization_batch_items BEGIN SELECT RAISE(ABORT,'immutable organization record'); END"
        )
    with pytest.raises(PVIError) as exc:
        validate_organization_batches(container.store.path)
    assert exc.value.code == "BACKUP_CORRUPT"
