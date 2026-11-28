"""Real 10,000-member capacity boundary with a valid synthetic SQL graph."""

import json

from sqlalchemy import text
from test_fixed_selections import detail, prepare
from test_manual_albums_contract import accept, album, album_get, select

from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import now
from pvi_core.platform.adapters.manual_backup import validate_manual_albums
from scripts.benchmark_fixed_selection import seed
from services.worker.main import run_worker


def seed_full_album(c, api, tmp_path, count=10000):
    c.settings.modules.collections = True
    seed(c, tmp_path, count + 1, 0)
    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE assets SET format='WEBP' WHERE asset_id=:i"), {"i": f"bench-asset-{count:05d}"}
        )
    value = album(api)
    selection, _ = prepare(api, query={"formats": ["PNG"]})
    run_worker(c, once=True)
    selection = detail(api, selection)
    batch = accept(api, value, selection)
    stamp = now()
    with c.store.write() as tx:
        prior = tx.connection.execute(
            text("SELECT event_id FROM manual_album_events WHERE album_id=:a"), {"a": value["album_id"]}
        ).scalar_one()
        snapshot = c.selections.selection_snapshot(tx, selection["selection_id"])
        events, members, results = [], [], []
        for n, item in enumerate(snapshot["items"]):
            event = {
                "format_version": 1,
                "event_id": f"full-album-event-{n}",
                "album_id": value["album_id"],
                "revision": n + 2,
                "previous_event_id": prior,
                "kind": "ADD",
                "created_at": stamp,
                "asset_id": item["asset_id"],
                "sha256": item["sha256"],
                "old_ordinal": None,
                "new_ordinal": n,
                "member_batch_id": batch["batch_id"],
                "attempt_id": batch["latest_attempt_id"],
            }
            events.append(event | {"data_json": canonical(event), "checksum": checksum(event)})
            members.append(
                {
                    "album_id": value["album_id"],
                    "asset_id": item["asset_id"],
                    "ordinal": n,
                    "last_event_id": event["event_id"],
                }
            )
            result = {
                "format_version": 1,
                "attempt_id": batch["latest_attempt_id"],
                "batch_id": batch["batch_id"],
                "album_id": value["album_id"],
                "asset_id": item["asset_id"],
                "outcome": "SUCCESS",
                "reason_code": None,
                "event_id": event["event_id"],
                "created_at": stamp,
                "album_revision_before": n + 1,
                "album_revision_after": n + 2,
            }
            results.append(result | {"data_json": canonical(result), "checksum": checksum(result)})
            prior = event["event_id"]
        tx.connection.execute(
            text(
                "INSERT INTO manual_album_events(event_id,album_id,revision,previous_event_id,kind,data_json,checksum) VALUES(:event_id,:album_id,:revision,:previous_event_id,:kind,:data_json,:checksum)"
            ),
            events,
        )
        tx.connection.execute(
            text("INSERT INTO manual_album_members VALUES(:album_id,:asset_id,:ordinal,:last_event_id)"),
            members,
        )
        tx.connection.execute(
            text(
                "INSERT INTO manual_member_results VALUES(:attempt_id,:asset_id,:batch_id,:outcome,:reason_code,:event_id,:data_json,:checksum)"
            ),
            results,
        )
        tx.connection.execute(
            text("UPDATE manual_albums SET revision=:r,updated_at=:t WHERE album_id=:a"),
            {"r": count + 1, "t": stamp, "a": value["album_id"]},
        )
        tx.connection.execute(
            text("UPDATE jobs SET state='SUCCEEDED',checkpoint_json=:d WHERE job_id=:j"),
            {"d": json.dumps({"stage": "ADD", "processed": count, "total": count}), "j": batch["job_id"]},
        )
        c.manual_member_batches.records.bump(tx, batch["batch_id"])
    validate_manual_albums(c.store.path)
    return value


def test_b23_04_capacity_rejects_10001_without_consuming_selection(container, client, tmp_path):
    value = seed_full_album(container, client, tmp_path)
    assert album_get(client, value)["member_count"] == 10000
    selection = select(container, client, ["bench-asset-10000"])
    response = accept(client, value, selection, status=409)
    assert response["error"]["code"] == "ALBUM_CAPACITY_EXCEEDED"
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM asset_selection_usage")).scalar_one() == 1
        assert tx.connection.execute(text("SELECT count(*) FROM manual_member_batches")).scalar_one() == 1
        assert tx.connection.execute(text("SELECT count(*) FROM manual_album_members")).scalar_one() == 10000
        assert c_no_usage(container, tx, selection)


def c_no_usage(c, tx, selection):
    return c.selections.get(tx, selection["selection_id"])["usage"] is None
