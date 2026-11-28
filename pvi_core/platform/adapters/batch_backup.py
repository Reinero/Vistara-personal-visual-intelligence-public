"""Read-only referential validation for organization batch backups."""

import json
import sqlite3
from contextlib import closing

from pvi_core.kernel.batch_organization import KIND, read_attempt, read_batch, read_item, validate_graph
from pvi_core.kernel.organization import read_event
from pvi_core.kernel.tag_types import checked
from pvi_core.kernel.types import PVIError

TABLES = {
    "asset_selection_usage",
    "organization_batches",
    "organization_attempts",
    "organization_batch_items",
}


def validate_organization_batches(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = int(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0].split("_", 1)[0]
            )
            present = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            jobs = {r["job_id"]: r for r in db.execute("SELECT * FROM jobs WHERE kind=?", (KIND,))}
            if version < 23:
                if present & TABLES or jobs:
                    raise ValueError("future organization records under old schema")
                return
            if not TABLES <= present:
                raise ValueError("organization tables missing")
            expected = {}
            for table in TABLES - {"organization_batches"}:
                expected[f"immutable_{table}"] = (
                    f"CREATE TRIGGER immutable_{table} BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'immutable organization record'); END"
                )
                expected[f"keep_{table}"] = (
                    f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'preserve organization record'); END"
                )
            expected["immutable_organization_command"] = (
                "CREATE TRIGGER immutable_organization_command BEFORE UPDATE OF batch_id,selection_id,command_json,command_checksum,created_at ON organization_batches BEGIN SELECT RAISE(ABORT,'immutable organization command'); END"
            )
            expected["keep_organization_batches"] = (
                "CREATE TRIGGER keep_organization_batches BEFORE DELETE ON organization_batches BEGIN SELECT RAISE(ABORT,'preserve organization batch'); END"
            )
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            if any(triggers.get(k) != v for k, v in expected.items()):
                raise ValueError("organization immutability missing")
            index = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='one_organization_success'"
            ).fetchone()
            if (
                not index
                or index[0]
                != "CREATE UNIQUE INDEX one_organization_success ON organization_batch_items(batch_id,asset_id,mode) WHERE outcome IN ('SUCCESS','NO_CHANGE')"
            ):
                raise ValueError("organization success uniqueness missing")
            batches = {r["batch_id"]: r for r in db.execute("SELECT * FROM organization_batches")}
            usages = {r["batch_id"]: r for r in db.execute("SELECT * FROM asset_selection_usage WHERE owner='assets.organization'")}
            if set(batches) != set(usages):
                raise ValueError("usage batch closure")
            bound_jobs, bound_attempts, bound_events = set(), set(), set()
            for bid, row in batches.items():
                batch = read_batch(row)
                selection = db.execute(
                    "SELECT * FROM asset_selections WHERE selection_id=?", (batch["selection_id"],)
                ).fetchone()
                snap = db.execute(
                    "SELECT * FROM asset_selection_snapshots WHERE selection_id=?", (batch["selection_id"],)
                ).fetchone()
                if not selection or not snap:
                    raise ValueError("selection or snapshot missing")
                view = dict(selection) | {"snapshot_checksum": snap["checksum"]}
                snapshot = checked(snap["data_json"], snap["checksum"])["items"]
                attempts = [
                    read_attempt(r)
                    for r in db.execute(
                        "SELECT * FROM organization_attempts WHERE batch_id=? ORDER BY ordinal", (bid,)
                    )
                ]
                for attempt in attempts:
                    job = jobs.get(attempt["job_id"])
                    if not job or job["job_id"] in bound_jobs or attempt["attempt_id"] in bound_attempts:
                        raise ValueError("attempt job ownership")
                    attempt["job"] = dict(job) | {
                        "payload": json.loads(job["payload_json"]),
                        "checkpoint": json.loads(job["checkpoint_json"]),
                    }
                    bound_jobs.add(job["job_id"])
                    bound_attempts.add(attempt["attempt_id"])
                results = [
                    read_item(r)
                    for r in db.execute(
                        "SELECT r.* FROM organization_batch_items r LEFT JOIN organization_attempts a USING(attempt_id) WHERE r.batch_id=? OR a.batch_id=? ORDER BY a.ordinal,r.asset_id",
                        (bid, bid),
                    )
                ]

                def event_reader(eid):
                    row = db.execute(
                        "SELECT * FROM asset_organization_events WHERE event_id=?", (eid,)
                    ).fetchone()
                    if not row:
                        raise ValueError("event missing")
                    return read_event(row)

                events = validate_graph(batch, usages[bid], view, snapshot, attempts, results, event_reader)
                if events & bound_events:
                    raise ValueError("event reused by another batch")
                bound_events.update(events)
            if (
                bound_jobs != set(jobs)
                or len(bound_attempts)
                != db.execute("SELECT count(*) FROM organization_attempts").fetchone()[0]
            ):
                raise ValueError("orphan attempt or job")
            if db.execute(
                "SELECT 1 FROM organization_batch_items i LEFT JOIN organization_attempts a USING(attempt_id) WHERE a.attempt_id IS NULL"
            ).fetchone():
                raise ValueError("orphan item")
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OverflowError,
        sqlite3.DatabaseError,
        PVIError,
    ) as exc:
        raise PVIError("BACKUP_CORRUPT", "批量整理指令、接受、尝试或逐项事件引用损坏", 409) from exc
