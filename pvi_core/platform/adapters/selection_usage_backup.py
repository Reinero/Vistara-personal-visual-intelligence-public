"""Always-on fixed owner registry for polymorphic selection usage."""

import sqlite3
from contextlib import closing

from pvi_core.kernel.types import PVIError

OWNERS = {
    "assets.organization": "organization_batches",
    "collections.manual_members": "manual_member_batches",
}


def validate_selection_owners(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = int(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0].split("_", 1)[0]
            )
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if version < 23:
                if "asset_selection_usage" in tables:
                    raise ValueError("future usage table under old schema")
                return
            allowed = {"assets.organization"} if version == 23 else set(OWNERS)
            for row in db.execute("SELECT * FROM asset_selection_usage"):
                if row["owner"] not in allowed:
                    raise ValueError("unknown selection owner")
                table = OWNERS[row["owner"]]
                batch = db.execute(
                    "SELECT selection_id,command_checksum FROM " + table + " WHERE batch_id=?",
                    (row["batch_id"],),
                ).fetchone()
                selection = db.execute(
                    "SELECT revision,cancel_requested FROM asset_selections WHERE selection_id=?",
                    (row["selection_id"],),
                ).fetchone()
                snap = db.execute(
                    "SELECT checksum FROM asset_selection_snapshots WHERE selection_id=?",
                    (row["selection_id"],),
                ).fetchone()
                if (
                    not batch
                    or batch[0] != row["selection_id"]
                    or batch[1] != row["command_checksum"]
                    or not selection
                    or type(row["accepted_selection_revision"]) is not int
                    or selection[0] != row["accepted_selection_revision"] + 1
                    or selection[1]
                    or not snap
                    or snap[0] != row["snapshot_checksum"]
                ):
                    raise ValueError("selection owner closure")
    except (ValueError, TypeError, KeyError, IndexError, sqlite3.DatabaseError) as exc:
        raise PVIError("BACKUP_CORRUPT", "选择用途与owner引用损坏", 409) from exc
