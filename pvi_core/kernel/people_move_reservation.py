"""Durable reservation shared by catalogue writers and the Windows file move coordinator."""

import json
import sqlite3
from contextlib import closing

from sqlalchemy import text

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError

KEY = "people-file-move"
ROOTS_KEY = KEY + ":libraries"


def pending_move(tx):
    value = tx.connection.execute(text("SELECT value FROM app_state WHERE name=:key"), {"key": KEY}).scalar()
    if value is None:
        return None
    try:
        envelope = json.loads(value)
        intent = envelope["data"]
        require(envelope["version"] == 1 and checksum(intent) == envelope["checksum"], "MOVE_RECOVERY_REQUIRED")
        return intent
    except (ValueError, TypeError, KeyError, PVIError) as exc:
        raise PVIError("MOVE_RECOVERY_REQUIRED", "原图改名或移动清单校验失败，请保留现有文件并检查图库。", 409) from exc


def move_record(intent):
    return json.dumps({"version": 1, "data": intent, "checksum": checksum(intent)})


def validate_move_backup(database_path):
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM app_state WHERE name IN (?,?)", (KEY, ROOTS_KEY)).fetchone():
            raise PVIError("MOVE_RECOVERY_REQUIRED", "请先恢复中断的原图改名或移动，再备份或恢复图库。", 409)



def require_unreserved_libraries(tx, libraries):
    raw = tx.connection.execute(text("SELECT value FROM app_state WHERE name=:key"), {"key": ROOTS_KEY}).scalar()
    require(not raw or set(libraries).isdisjoint(json.loads(raw)),
            "PEOPLE_MOVE_BUSY", "请等待相关合集的原图改名、移动或恢复完成。")


def file_reserved(tx, file_id):
    move = pending_move(tx)
    return bool(move and any(row["file_id"] == file_id for row in move["rows"]))


def require_unreserved_file(tx, file_id):
    require(not file_reserved(tx, file_id), "PEOPLE_MOVE_BUSY", "此文件正在改名、移动或恢复。")
