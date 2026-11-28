"""Compact MOVE v2 remains fully replayable alongside immutable v1 events."""

import json
import sqlite3

import pytest
from test_manual_albums_contract import album_control, album_get, filled, members

from pvi_core.bootstrap.container import maintenance
from pvi_core.kernel.manual_albums import MAX_ORDINAL, move_order, read_event
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError, now
from pvi_core.platform.adapters.manual_backup import validate_manual_albums


@pytest.fixture(autouse=True)
def enable_manual_module(container):
    container.settings.modules.collections = True


def test_v1_and_v2_move_events_replay_and_backup_without_rewriting_old_history(
    container, client, source, tmp_path
):
    value, _ = filled(container, client, source, 3)
    before = [
        {"asset_id": row["asset_id"], "ordinal": row["ordinal"]} for row in members(client, value)["items"]
    ]
    old_order = [row["asset_id"] for row in before]
    legacy_order = [old_order[-1]] + old_order[:-1]
    with container.store.write() as tx:
        legacy = container.manual_albums.records.append(
            tx,
            value["album_id"],
            "MOVE",
            {
                "before": before,
                "after": [{"asset_id": aid, "ordinal": n} for n, aid in enumerate(legacy_order)],
            },
        )
    assert [row["asset_id"] for row in members(client, value)["items"]] == legacy_order
    album_control(client, value, "move-member", asset_id=legacy_order[0], before_asset_id=None)
    assert [row["asset_id"] for row in members(client, value)["items"]] == old_order
    with sqlite3.connect(container.store.path) as db:
        moves = db.execute(
            "SELECT data_json,checksum FROM manual_album_events WHERE kind='MOVE' ORDER BY revision"
        ).fetchall()
        assert json.loads(moves[0][0]) == legacy and moves[0][0] == canonical(legacy)
        compact = json.loads(moves[1][0])
        assert compact["format_version"] == 2 and compact["action"] == "MOVE"
        assert "before" not in compact and "after" not in compact and len(moves[1][0].encode()) < 1024
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "mixed-backup")
    maintenance().restore(tmp_path / "mixed-backup", tmp_path / "restored")
    validate_manual_albums(tmp_path / "restored/db/pvi.sqlite3")


@pytest.mark.parametrize(
    "damage",
    [
        "unknown_asset",
        "old_ordinal",
        "unknown_target",
        "target_ordinal",
        "self_target",
        "no_change",
        "fake_normalize",
        "unknown_format",
        "unknown_field",
    ],
)
def test_compact_move_rehashed_bad_anchors_are_rejected(container, client, source, damage):
    value, _ = filled(container, client, source, 3)
    before = members(client, value)["items"]
    album_control(
        client, value, "move-member", asset_id=before[-1]["asset_id"], before_asset_id=before[0]["asset_id"]
    )
    with sqlite3.connect(container.store.path) as db:
        trigger = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='immutable_manual_album_events'"
        ).fetchone()[0]
        db.execute("DROP TRIGGER immutable_manual_album_events")
        eid, raw = db.execute(
            "SELECT event_id,data_json FROM manual_album_events WHERE kind='MOVE'"
        ).fetchone()
        data = json.loads(raw)
        if damage == "unknown_asset":
            data["asset_id"] = "not-a-member"
        elif damage == "old_ordinal":
            data["old_ordinal"] += 1
        elif damage == "unknown_target":
            data["before_asset_id"] = "not-a-member"
        elif damage == "target_ordinal":
            data["old_target_ordinal"] += 1
        elif damage == "self_target":
            data["before_asset_id"], data["old_target_ordinal"] = data["asset_id"], data["old_ordinal"]
        elif damage == "no_change":
            data.update(
                asset_id=before[0]["asset_id"],
                old_ordinal=before[0]["ordinal"],
                before_asset_id=before[1]["asset_id"],
                old_target_ordinal=before[1]["ordinal"],
            )
        elif damage == "fake_normalize":
            data.update(
                action="NORMALIZE",
                asset_id=None,
                before_asset_id=None,
                old_ordinal=None,
                old_target_ordinal=None,
            )
        elif damage == "unknown_format":
            data["format_version"] = 3
        else:
            data["unexpected"] = True
        db.execute(
            "UPDATE manual_album_events SET data_json=?,checksum=? WHERE event_id=?",
            (canonical(data), checksum(data), eid),
        )
        db.execute(trigger)
    response = client.get("/api/manual-albums/" + value["album_id"])
    assert response.status_code == 409 and response.json()["error"]["code"] == "MANUAL_ALBUM_CORRUPT"
    with pytest.raises(PVIError) as exc:
        validate_manual_albums(container.store.path)
    assert exc.value.code == "BACKUP_CORRUPT"


def test_normalize_requires_real_ordinal_exhaustion_and_preserves_order():
    event = {
        "format_version": 2,
        "event_id": "normalize",
        "album_id": "album",
        "revision": 99,
        "previous_event_id": "parent",
        "kind": "MOVE",
        "created_at": now(),
        "action": "NORMALIZE",
        "asset_id": None,
        "before_asset_id": None,
        "old_ordinal": None,
        "old_target_ordinal": None,
    }
    decoded = read_event(event | {"data_json": canonical(event), "checksum": checksum(event)})
    assert move_order({"b": {"ordinal": MAX_ORDINAL}, "a": {"ordinal": MAX_ORDINAL - 1}}, decoded) == [
        "a",
        "b",
    ]
    for state in ({}, {"a": {"ordinal": 0}}, {"a": {"ordinal": MAX_ORDINAL - 1}}):
        with pytest.raises(PVIError) as exc:
            move_order(state, decoded)
        assert exc.value.code == "MANUAL_ALBUM_CORRUPT"


def test_same_position_move_still_does_not_append_event(container, client, source):
    value, _ = filled(container, client, source, 3)
    before = members(client, value)["items"]
    original_revision = album_get(client, value)["revision"]
    result = album_control(
        client, value, "move-member", asset_id=before[0]["asset_id"], before_asset_id=before[1]["asset_id"]
    )
    assert result["revision"] == original_revision and not result["operation_receipt"]["changed"]
    result = album_control(
        client, value, "move-member", asset_id=before[-1]["asset_id"], before_asset_id=None
    )
    assert result["revision"] == original_revision and not result["operation_receipt"]["changed"]


@pytest.mark.parametrize("damage", ["ordinal", "member_event", "album_name", "extra_event"])
def test_control_post_write_projection_damage_rolls_back_before_receipt(
    container, client, source, monkeypatch, damage
):
    from sqlalchemy import text

    value, _ = filled(container, client, source, 3)
    before = members(client, value)["items"]
    current = album_get(client, value)
    original = container.manual_albums.records.append

    def damaged(tx, identity, kind, extra):
        event = original(tx, identity, kind, extra)
        if damage == "ordinal":
            tx.connection.execute(
                text("UPDATE manual_album_members SET ordinal=ordinal+100 WHERE album_id=:i"), {"i": identity}
            )
        elif damage == "member_event":
            old_event = tx.connection.execute(
                text("SELECT event_id FROM manual_album_events WHERE album_id=:i AND revision=1"),
                {"i": identity},
            ).scalar_one()
            tx.connection.execute(
                text("UPDATE manual_album_members SET last_event_id=:e WHERE album_id=:i"),
                {"i": identity, "e": old_event},
            )
        elif damage == "album_name":
            tx.connection.execute(
                text("UPDATE manual_albums SET name='unrequested-name' WHERE album_id=:i"), {"i": identity}
            )
        else:
            original(tx, identity, "RENAME", {"old_name": current["name"], "new_name": "extra-event"})
        return event

    monkeypatch.setattr(container.manual_albums.records, "append", damaged)
    route = "/api/manual-albums/" + value["album_id"] + "/move-member"
    body = {
        "expected_revision": current["revision"],
        "asset_id": before[-1]["asset_id"],
        "before_asset_id": before[0]["asset_id"],
    }
    response = client.post(route, json=body, headers={"Idempotency-Key": "post-state-fault"})
    assert response.status_code == 409 and response.json()["error"]["code"] == "MANUAL_ALBUM_CORRUPT"
    assert album_get(client, value)["revision"] == current["revision"]
    assert members(client, value)["items"] == before
    with container.store.read() as tx:
        assert (
            tx.connection.execute(
                text("SELECT count(*) FROM operation_receipts WHERE key='post-state-fault'")
            ).scalar_one()
            == 0
        )
    monkeypatch.setattr(container.manual_albums.records, "append", original)
    response = client.post(route, json=body, headers={"Idempotency-Key": "post-state-fault"})
    assert response.status_code == 200 and response.json()["operation_receipt"]["changed"]


def test_control_checks_no_change_projection_and_replays_prefix_once(container, client, source, monkeypatch):
    from sqlalchemy import text

    value, _ = filled(container, client, source, 3)
    current = album_get(client, value)
    original = container.manual_albums.records.history
    calls = []

    def count(tx, identity):
        calls.append(identity)
        return original(tx, identity)

    monkeypatch.setattr(container.manual_albums.records, "history", count)
    result = album_control(client, value, "rename", name="new-name")
    # album_control itself loads the current Album, followed by one writer replay.
    assert len(calls) == 2 and result["operation_receipt"]["changed"]

    def corrupt_after_verified_prefix(tx, identity):
        history = original(tx, identity)
        tx.connection.execute(
            text("UPDATE manual_album_members SET ordinal=ordinal+100 WHERE album_id=:i"), {"i": identity}
        )
        return history

    monkeypatch.setattr(container.manual_albums.records, "history", corrupt_after_verified_prefix)
    response = client.post(
        "/api/manual-albums/" + value["album_id"] + "/rename",
        json={"expected_revision": result["revision"], "name": result["name"]},
        headers={"Idempotency-Key": "no-change-fault"},
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "MANUAL_ALBUM_CORRUPT"
    monkeypatch.setattr(container.manual_albums.records, "history", original)
    assert album_get(client, value)["revision"] == current["revision"] + 1


@pytest.mark.parametrize("bad_ordinal", [False, 0.0])
def test_legacy_move_before_rejects_noninteger_ordinal_even_with_valid_hash(bad_ordinal):
    event = {
        "format_version": 1,
        "event_id": "move",
        "album_id": "album",
        "revision": 4,
        "previous_event_id": "parent",
        "kind": "MOVE",
        "created_at": now(),
        "before": [{"asset_id": "a", "ordinal": bad_ordinal}, {"asset_id": "b", "ordinal": 1}],
        "after": [{"asset_id": "b", "ordinal": 0}, {"asset_id": "a", "ordinal": 1}],
    }
    decoded = read_event(event | {"data_json": canonical(event), "checksum": checksum(event)})
    with pytest.raises(PVIError) as exc:
        move_order({"a": {"ordinal": 0}, "b": {"ordinal": 1}}, decoded)
    assert exc.value.code == "MANUAL_ALBUM_CORRUPT"
