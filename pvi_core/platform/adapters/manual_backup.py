"""Manual-album schema and graph validation, also loaded when collections is disabled."""

import json
import sqlite3
from contextlib import closing

from pvi_core.kernel.manual_albums import replay
from pvi_core.kernel.manual_members import KIND, read_attempt, read_batch, read_result, validate_graph
from pvi_core.kernel.tag_types import checked
from pvi_core.kernel.types import PVIError

TABLES = {
    "manual_albums",
    "manual_album_events",
    "manual_album_members",
    "manual_member_batches",
    "manual_member_attempts",
    "manual_member_results",
}


def validate_manual_albums(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            version = int(
                db.execute("SELECT version_num FROM alembic_version").fetchone()[0].split("_", 1)[0]
            )
            present = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            jobs = {r["job_id"]: r for r in db.execute("SELECT * FROM jobs WHERE kind=?", (KIND,))}
            if version < 24:
                if present & TABLES or jobs:
                    raise ValueError("future manual album records under old schema")
                return
            if not TABLES <= present:
                raise ValueError("manual tables missing")
            expected = {}
            for table in ("manual_album_events", "manual_member_attempts", "manual_member_results"):
                expected[f"immutable_{table}"] = (
                    f"CREATE TRIGGER immutable_{table} BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'immutable manual record'); END"
                )
                expected[f"keep_{table}"] = (
                    f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'preserve manual record'); END"
                )
            expected["immutable_manual_member_command"] = (
                "CREATE TRIGGER immutable_manual_member_command BEFORE UPDATE OF batch_id,album_id,selection_id,command_json,command_checksum,created_at ON manual_member_batches BEGIN SELECT RAISE(ABORT,'immutable manual command'); END"
            )
            for table in ("manual_member_batches", "manual_albums"):
                expected[f"keep_{table}"] = (
                    f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'preserve manual record'); END"
                )
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            if any(triggers.get(k) != v for k, v in expected.items()):
                raise ValueError("manual immutability missing")
            index = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='one_manual_member_success'"
            ).fetchone()
            if (
                not index
                or index[0]
                != "CREATE UNIQUE INDEX one_manual_member_success ON manual_member_results(batch_id,asset_id) WHERE outcome IN ('SUCCESS','NO_CHANGE')"
            ):
                raise ValueError("manual success uniqueness missing")
            histories = {}
            all_member_events = set()
            for album in db.execute("SELECT * FROM manual_albums"):
                history = replay(
                    db.execute(
                        "SELECT * FROM manual_album_events WHERE album_id=? ORDER BY revision",
                        (album["album_id"],),
                    )
                )
                if any(album[k] != history["album"][k] for k in history["album"]):
                    raise ValueError("album projection differs from history")
                members = db.execute(
                    "SELECT * FROM manual_album_members WHERE album_id=? ORDER BY ordinal",
                    (album["album_id"],),
                ).fetchall()
                expected_members = sorted(history["members"].values(), key=lambda r: r["ordinal"])
                if len(members) != len(expected_members) or any(
                    any(a[k] != b[k] for k in ("asset_id", "ordinal", "last_event_id"))
                    for a, b in zip(members, expected_members)
                ):
                    raise ValueError("member projection differs from history")
                for event in history["events"].values():
                    if event["kind"] in {"ADD", "REMOVE"}:
                        asset = db.execute(
                            "SELECT sha256 FROM assets WHERE asset_id=?", (event["asset_id"],)
                        ).fetchone()
                        if not asset or asset[0] != event["sha256"]:
                            raise ValueError("album event asset identity")
                        all_member_events.add(event["event_id"])
                histories[album["album_id"]] = history
            if (
                sum(len(h["events"]) for h in histories.values())
                != db.execute("SELECT count(*) FROM manual_album_events").fetchone()[0]
                or sum(len(h["members"]) for h in histories.values())
                != db.execute("SELECT count(*) FROM manual_album_members").fetchone()[0]
            ):
                raise ValueError("orphan album event or member")
            batches = {
                r["batch_id"]: read_batch(r) for r in db.execute("SELECT * FROM manual_member_batches")
            }
            usages = {
                r["batch_id"]: dict(r)
                for r in db.execute(
                    "SELECT * FROM asset_selection_usage WHERE owner='collections.manual_members'"
                )
            }
            if set(batches) != set(usages):
                raise ValueError("manual usage closure")
            bound_jobs, bound_attempts, bound_events, active_albums = set(), set(), set(), set()
            for bid, batch in batches.items():
                usage = usages[bid]
                selection = db.execute(
                    "SELECT * FROM asset_selections WHERE selection_id=?", (batch["selection_id"],)
                ).fetchone()
                snap = db.execute(
                    "SELECT * FROM asset_selection_snapshots WHERE selection_id=?", (batch["selection_id"],)
                ).fetchone()
                if (
                    not selection
                    or not snap
                    or usage["selection_id"] != batch["selection_id"]
                    or usage["snapshot_checksum"] != snap["checksum"]
                    or selection["cancel_requested"]
                    or type(usage["accepted_selection_revision"]) is not int
                    or usage["accepted_selection_revision"] + 1 != selection["revision"]
                ):
                    raise ValueError("manual selection binding")
                view = dict(selection) | {"snapshot_checksum": snap["checksum"], "usage": usage}
                snapshot = checked(snap["data_json"], snap["checksum"])
                attempts = [
                    read_attempt(r)
                    for r in db.execute(
                        "SELECT * FROM manual_member_attempts WHERE batch_id=? ORDER BY sequence", (bid,)
                    )
                ]
                for attempt in attempts:
                    job = jobs.get(attempt["job_id"])
                    if not job or job["job_id"] in bound_jobs or attempt["attempt_id"] in bound_attempts:
                        raise ValueError("manual job ownership")
                    attempt["job"] = dict(job) | {
                        "payload": json.loads(job["payload_json"]),
                        "checkpoint": json.loads(job["checkpoint_json"]),
                    }
                    bound_jobs.add(job["job_id"])
                    bound_attempts.add(attempt["attempt_id"])
                results = [
                    read_result(r)
                    for r in db.execute(
                        "SELECT r.* FROM manual_member_results r LEFT JOIN manual_member_attempts a USING(attempt_id) WHERE r.batch_id=? OR a.batch_id=? ORDER BY a.sequence,r.asset_id",
                        (bid, bid),
                    )
                ]
                events = validate_graph(
                    batch, view, snapshot, attempts, results, histories[batch["album_id"]]
                )
                if events & bound_events:
                    raise ValueError("member event reused")
                bound_events.update(events)
                if attempts[-1]["job"]["state"] in {"QUEUED", "RUNNING"}:
                    if batch["album_id"] in active_albums:
                        raise ValueError("two active batches for one album")
                    active_albums.add(batch["album_id"])
            if (
                bound_jobs != set(jobs)
                or len(bound_attempts)
                != db.execute("SELECT count(*) FROM manual_member_attempts").fetchone()[0]
                or bound_events != all_member_events
            ):
                raise ValueError("orphan manual job, attempt or member event")
            if db.execute(
                "SELECT 1 FROM manual_member_results r LEFT JOIN manual_member_attempts a USING(attempt_id) WHERE a.attempt_id IS NULL"
            ).fetchone():
                raise ValueError("orphan manual result")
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
        raise PVIError("BACKUP_CORRUPT", "手动相册历史、投影、成员批次或引用损坏", 409) from exc
