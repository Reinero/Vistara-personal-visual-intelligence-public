"""Manual owner backup closure and immutable historical result evidence."""

import json
import sqlite3

import pytest
from sqlalchemy import text
from test_manual_albums_contract import (
    accept,
    album,
    album_control,
    batch_get,
    filled,
    pool,
    select,
)

from pvi_core.bootstrap.container import maintenance
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.manual_backup import validate_manual_albums
from services.worker.main import run_worker


@pytest.fixture(autouse=True)
def enable_manual_module(container):
    container.settings.modules.collections = True


@pytest.mark.parametrize("state", ["empty", "pending", "succeeded", "archived"])
def test_manual_backup_preserves_album_graph(container, client, source, tmp_path, state):
    pool(container, client, source)
    value = album(client)
    if state != "empty":
        batch = accept(client, value, select(container, client))
        if state != "pending":
            run_worker(container, once=True)
            assert batch_get(client, batch)["state"] == "SUCCEEDED"
        if state == "archived":
            album_control(client, value, "archive")
    maintenance().backup(container.store, container.settings.data_dir, tmp_path / "backup")
    maintenance().restore(tmp_path / "backup", tmp_path / "restored")
    validate_manual_albums(tmp_path / "restored/db/pvi.sqlite3")
    with (
        sqlite3.connect(container.store.path) as original,
        sqlite3.connect(tmp_path / "restored/db/pvi.sqlite3") as restored,
    ):
        for table in (
            "manual_albums",
            "manual_album_events",
            "manual_album_members",
            "manual_member_batches",
            "manual_member_attempts",
            "manual_member_results",
            "asset_selection_usage",
        ):
            assert (
                original.execute("SELECT * FROM " + table).fetchall()
                == restored.execute("SELECT * FROM " + table).fetchall()
            )


def rewrite(db, table, identity_column, identity, data, trigger, json_column="data_json"):
    sql = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (trigger,)).fetchone()[0]
    db.execute("DROP TRIGGER " + trigger)
    db.execute(
        f"UPDATE {table} SET {json_column}=?,checksum=? WHERE {identity_column}=?",
        (canonical(data), checksum(data), identity),
    )
    db.execute(sql)


@pytest.mark.parametrize(
    "damage",
    [
        "projection",
        "event_owner",
        "event_format",
        "target",
        "result_owner",
        "false_no_change",
        "usage",
        "job",
        "index",
        "trigger",
        "old_marker",
    ],
)
def test_f09_manual_backup_rejects_rehashed_corruption(container, client, source, damage):
    value, _ = filled(container, client, source)
    with sqlite3.connect(container.store.path) as db:
        if damage == "projection":
            db.execute("UPDATE manual_album_members SET ordinal=ordinal+100")
        elif damage in {"event_owner", "event_format"}:
            eid, raw = db.execute(
                "SELECT event_id,data_json FROM manual_album_events WHERE kind='ADD' LIMIT 1"
            ).fetchone()
            data = json.loads(raw)
            data["album_id" if damage == "event_owner" else "format_version"] = (
                "foreign-album" if damage == "event_owner" else 2
            )
            rewrite(db, "manual_album_events", "event_id", eid, data, "immutable_manual_album_events")
        elif damage == "target":
            aid, raw = db.execute(
                "SELECT attempt_id,targets_json FROM manual_member_attempts LIMIT 1"
            ).fetchone()
            data = json.loads(raw)
            data["targets"][0]["asset_id"] = "outside-fixed-scope"
            rewrite(
                db,
                "manual_member_attempts",
                "attempt_id",
                aid,
                data,
                "immutable_manual_member_attempts",
                "targets_json",
            )
        elif damage in {"result_owner", "false_no_change"}:
            aid, raw = db.execute("SELECT asset_id,data_json FROM manual_member_results LIMIT 1").fetchone()
            data = json.loads(raw)
            if damage == "result_owner":
                data["album_id"] = "foreign-album"
                rewrite(db, "manual_member_results", "asset_id", aid, data, "immutable_manual_member_results")
            else:
                data.update(
                    outcome="NO_CHANGE", event_id=None, album_revision_after=data["album_revision_before"]
                )
                sql = db.execute(
                    "SELECT sql FROM sqlite_master WHERE name='immutable_manual_member_results'"
                ).fetchone()[0]
                db.execute("DROP TRIGGER immutable_manual_member_results")
                db.execute(
                    "UPDATE manual_member_results SET outcome='NO_CHANGE',event_id=NULL,data_json=?,checksum=? WHERE asset_id=?",
                    (canonical(data), checksum(data), aid),
                )
                db.execute(sql)
        elif damage == "usage":
            sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='immutable_asset_selection_usage'"
            ).fetchone()[0]
            db.execute("DROP TRIGGER immutable_asset_selection_usage")
            db.execute("UPDATE asset_selection_usage SET command_checksum='wrong'")
            db.execute(sql)
        elif damage == "job":
            db.execute("UPDATE jobs SET payload_json='[]' WHERE kind='collections.manual_members'")
        elif damage == "index":
            db.execute("DROP INDEX one_manual_member_success")
        elif damage == "trigger":
            db.execute("DROP TRIGGER keep_manual_album_events")
        else:
            db.execute("UPDATE alembic_version SET version_num='0023_organization_batches'")
    with pytest.raises(PVIError) as exc:
        validate_manual_albums(container.store.path)
    assert exc.value.code == "BACKUP_CORRUPT"
    if damage not in {"index", "trigger", "old_marker"}:
        response = (
            client.get("/api/manual-albums/" + value["album_id"])
            if damage in {"projection", "event_owner", "event_format"}
            else client.get("/api/manual-member-batches/" + db_batch(container))
        )
        assert response.status_code == 409


def db_batch(c):
    with c.store.read() as tx:
        return tx.connection.execute(text("SELECT batch_id FROM manual_member_batches")).scalar_one()


def test_f10_real_schema23_restore_upgrade_preserves_org_receipts_then_both_owners(
    container, client, source, tmp_path
):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient
    from test_annotations_api import post
    from test_organization_batches import accept as org_accept

    from pvi_core.bootstrap.container import build
    from pvi_core.platform.adapters.database import Database
    from services.api.app import create_app

    pool(container, client, source, 1)
    selection = select(container, client)
    organization, original_body = org_accept(
        client, selection, {"operation": "SET_FAVORITE", "favorite": True}, key="old-organization-receipt"
    )
    run_worker(container, once=True)
    old_dir = tmp_path / "real-schema23"
    legacy = Database(old_dir)
    legacy.path.parent.mkdir(parents=True)
    for directory in ("runtime", "staging", "config", "thumbnails"):
        (old_dir / directory).mkdir()
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with legacy.engine.connect() as connection:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "0023_organization_batches")
        connection.commit()
    # Populate an actual 0023 DDL with synthetic existing facts. No future
    # tables/markers are removed and no downgrade is executed.
    with sqlite3.connect(container.store.path) as src, sqlite3.connect(legacy.path) as dst:
        tables = [
            r[0]
            for r in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name!='alembic_version'"
            )
        ]
        for table in tables:
            where = " WHERE name NOT IN ('tag_aliases','sidebar_visible')" if table == "revisions" else ""
            columns = ",".join(row[1] for row in dst.execute("PRAGMA table_info(" + table + ")"))
            rows = src.execute("SELECT " + columns + " FROM " + table + where).fetchall()
            if rows:
                dst.executemany(
                    "INSERT OR REPLACE INTO " + table + " VALUES(" + ",".join("?" for _ in rows[0]) + ")",
                    rows,
                )
        assert (
            dst.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            == "0023_organization_batches"
        )
        original = {
            table: dst.execute("SELECT * FROM " + table + " ORDER BY rowid").fetchall()
            for table in (
                "asset_selection_usage",
                "asset_selection_snapshots",
                "operation_receipts",
                "asset_organization_events",
            )
        }
    maintenance().backup(legacy, old_dir, tmp_path / "legacy-backup")
    maintenance().restore(tmp_path / "legacy-backup", tmp_path / "upgraded")
    legacy.engine.dispose()
    upgraded = build(
        container.settings.model_copy(update={"data_dir": tmp_path / "upgraded"}), initialize=True
    )
    try:
        with sqlite3.connect(upgraded.store.path) as db:
            for table, rows in original.items():
                assert db.execute("SELECT * FROM " + table + " ORDER BY rowid").fetchall() == rows
            assert (
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == SCHEMA_HEAD
            )
        with TestClient(create_app(upgraded, "upgraded-session")) as api:
            api.headers.update({"Authorization": "Bearer upgraded-session"})
            assert (
                post(
                    api,
                    "/api/organization-batches",
                    original_body,
                    key="old-organization-receipt",
                    status=202,
                )
                == organization
            )
            value = album(api)
            manual = accept(api, value, select(upgraded, api))
            run_worker(upgraded, once=True)
            assert batch_get(api, manual)["state"] == "SUCCEEDED"
        maintenance().backup(upgraded.store, upgraded.settings.data_dir, tmp_path / "both-owners")
        maintenance().restore(tmp_path / "both-owners", tmp_path / "both-restored")
        with sqlite3.connect(tmp_path / "both-restored/db/pvi.sqlite3") as db:
            assert {r[0] for r in db.execute("SELECT owner FROM asset_selection_usage")} == {
                "assets.organization",
                "collections.manual_members",
            }
            assert (
                db.execute(
                    "SELECT result_json FROM operation_receipts WHERE key='old-organization-receipt'"
                ).fetchone()[0]
                == original["operation_receipts"][-1][5]
            )
    finally:
        upgraded.store.engine.dispose()
