import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, create_engine, event, text
from sqlalchemy.exc import OperationalError

from pvi_core.kernel.browse_timing import elapsed, measure
from pvi_core.kernel.time_bounds import iso_utc_nanoseconds
from pvi_core.kernel.types import PVIError, now, uid
from pvi_core.platform.adapters.write_samples import samples

SCHEMA_HEAD = "0047_prediction_run_lookup"


def file_birth_ns(path):
    try:
        info = os.stat(path, follow_symlinks=False)
        return getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else None)
    except OSError:
        return None


@dataclass
class SQLTransaction:
    connection: Connection
    organization_checked_at: int | None = None


class Database:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "db" / "pvi.sqlite3"
        self.engine = create_engine(
            f"sqlite:///{self.path.as_posix()}", connect_args={"timeout": 5}, hide_parameters=True
        )

        @event.listens_for(self.engine, "connect")
        def configure(dbapi, _):
            dbapi.isolation_level = None
            dbapi.execute("PRAGMA foreign_keys=ON")
            dbapi.execute("PRAGMA busy_timeout=5000")
            dbapi.create_function(
                "pvi_casefold",
                1,
                lambda value: value.casefold() if value is not None else None,
                deterministic=True,
            )
            dbapi.create_function("pvi_iso_ns", 1, lru_cache(maxsize=4096)(iso_utc_nanoseconds), deterministic=True)
            dbapi.create_function("pvi_file_birth_ns", 1, file_birth_ns)
            from pvi_core.platform.file_safety import path_key

            dbapi.create_function(
                "pvi_scan_path", 2, lambda root, relative: path_key(Path(root) / relative), deterministic=True
            )

    def initialize(self):
        new_database = not self.path.exists() or self.path.stat().st_size == 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        cfg = Config()
        cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[3] / "migrations"))
        with self.engine.connect() as conn:
            if new_database:
                conn.exec_driver_sql("PRAGMA auto_vacuum=INCREMENTAL")
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.commit()
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            try:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "head")
                if conn.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                    raise PVIError(
                        "MIGRATION_FOREIGN_KEY_INVALID", "Migration would leave dangling references", 409
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.exec_driver_sql("PRAGMA foreign_keys=ON")
                conn.commit()
        with self.write() as tx:
            tx.connection.execute(
                text("INSERT OR IGNORE INTO app_state(name,value) VALUES('local_user_id',:v)"), {"v": uid()}
            )
            for name in ("catalog", "taxonomy", "activation", "capability"):
                tx.connection.execute(
                    text("INSERT OR IGNORE INTO revisions(name,value) VALUES(:n,0)"), {"n": name}
                )

    def check_schema(self, allow_old=False):
        if not self.path.exists():
            raise PVIError("DATABASE_NOT_INITIALIZED", "Run pvi init first", 503)
        with self.read() as tx:
            version = tx.connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        if version != SCHEMA_HEAD and not (
            allow_old
            and version
            in {
                "0001_foundation",
                "0002_visual_search",
                "0003_annotations",
                "0004_annotation_workbench",
                "0005_evaluation_reports",
                "0006_retrieval_plans",
                "0007_sealed_access",
                "0008_sealed_collection",
                "0009_sealed_execution",
                "0010_auto_tags",
                "0011_tag_projections",
                "0012_collections",
                "0013_tag_review",
                "0014_model_sources",
                "0015_source_publication",
                "0016_source_corrections",
                "0017_read_integrity",
                "0018_scoped_preparations",
                "0019_scoped_execution",
                "0020_ingest_handoffs",
                "0021_asset_organization",
                "0022_fixed_selections",
                "0023_organization_batches",
                "0024_manual_albums",
                "0025_execution_recipes",
                "0026_device_fallback",
                "0027_user_tag_aliases",
                "0028_people",
                "0029_collection_lifecycle",
                "0030_capacity_browse",
                "0031_source_input_pages",
                "0032_people_ann_changes",
                "0033_source_input_revision",
                "0034_source_input_artifact",
                "0035_source_input_page_codec",
                "0036_source_input_page_pool",
                "0037_source_build_checkpoints",
                "0038_ingest_failure_details",
                "0039_home_exact_count",
                "0040_digikam_catalog",
                "0041_people_asset_lookup",
                "0042_sidebar_visibility",
                "0043_digikam_import",
                "0044_digikam_ratings",
                "0045_digikam_comments",
                "0046_people_distance_rows",
            }
        ):
            raise PVIError("SCHEMA_MISMATCH", "Unsupported database revision", 503)

    def schema_version(self):
        with self.read() as tx:
            return tx.connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()

    def local_user(self, tx):
        return tx.connection.execute(
            text("SELECT value FROM app_state WHERE name='local_user_id'")
        ).scalar_one()

    def event_cutoff(self, tx):
        return tx.connection.execute(text("SELECT COALESCE(MAX(event_seq),0) FROM audit_events")).scalar_one()

    def audit(self, tx, kind, identity, data):
        result = tx.connection.execute(
            text(
                "INSERT INTO audit_events(kind,entity_id,local_user_id,data_json,created_at) VALUES(:k,:i,:u,:d,:t)"
            ),
            {"k": kind, "i": identity, "u": self.local_user(tx), "d": json.dumps(data), "t": now()},
        )
        return result.lastrowid

    def audit_history(self, tx, identity, kinds):
        from sqlalchemy import bindparam

        rows = tx.connection.execute(
            text(
                "SELECT * FROM audit_events WHERE entity_id=:i AND local_user_id=:u AND kind IN :k ORDER BY event_seq DESC"
            ).bindparams(bindparam("k", expanding=True)),
            {"i": identity, "u": self.local_user(tx), "k": kinds},
        ).mappings()
        result = []
        for row in rows:
            value = dict(row)
            value["data"] = json.loads(value.pop("data_json"))
            result.append(value)
        return result

    def active(self, tx, kind="visual"):
        row = (
            tx.connection.execute(text("SELECT * FROM active_artifacts WHERE kind=:k"), {"k": kind})
            .mappings()
            .first()
        )
        return dict(row) if row else {"artifact_id": None, "revision": 0, "kind": kind}

    def activate(self, tx, identity, expected_revision, kind="visual"):
        current = self.active(tx, kind)
        if current["revision"] != expected_revision:
            raise PVIError("INDEX_REVISION_CONFLICT", "Active index changed; refresh before activating", 409)
        tx.connection.execute(
            text(
                "INSERT INTO active_artifacts VALUES(:k,:id,:v) ON CONFLICT(kind) DO UPDATE SET artifact_id=:id,revision=:v"
            ),
            {"k": kind, "id": identity, "v": expected_revision + 1},
        )
        self.bump(tx, "index")
        self.bump(tx, "capability")
        return self.active(tx, kind)

    @contextmanager
    def read(self):
        start = time.perf_counter()
        with self.engine.connect() as conn:
            elapsed("connect", start)
            with measure("begin"):
                conn.exec_driver_sql("BEGIN")
            try:
                with measure("read"):
                    yield SQLTransaction(conn)
            finally:
                with measure("rollback"):
                    conn.rollback()

    @contextmanager
    def write(self):
        trace = samples.remaining
        if trace:
            wall, start = time.time(), time.perf_counter()
        with self.engine.connect() as conn:
            if trace:
                connected = time.perf_counter()
            try:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            except OperationalError as exc:
                code = getattr(exc.orig, "sqlite_errorcode", 0)
                if code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise PVIError("DATABASE_BUSY", "Database write lock is temporarily busy", 503) from exc
                raise
            if trace:
                acquired = time.perf_counter()
            try:
                yield SQLTransaction(conn)
                if trace:
                    ready = time.perf_counter()
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            if trace:
                samples.record(wall, start, connected, acquired, ready, time.perf_counter())

    def revision(self, tx, name="catalog"):
        value = tx.connection.execute(
            text("SELECT value FROM revisions WHERE name=:n"), {"n": name}
        ).scalar_one_or_none()
        if type(value) is not int or value < 0:
            raise PVIError("REVISION_STATE_INVALID", "持久水位缺失或类型无效，请恢复有效备份", 409)
        return value

    def bump(self, tx, name="catalog", *, catalog_append=False, file_library=None):
        if file_library is not None:
            if name != "catalog":
                raise ValueError("Only catalog changes may be scoped to library files")
            tx.connection.exec_driver_sql(
                """INSERT INTO app_state(name,value) VALUES(?,1)
                   ON CONFLICT(name) DO UPDATE SET value=CAST(value AS INTEGER)+1""",
                [("catalog-files:all",), ("catalog-files:" + file_library,)],
            )
        if catalog_append:
            if name != "catalog":
                raise ValueError("Only catalog revisions can be append-only")
            tx.connection.execute(text(
                "INSERT INTO revisions(name,value) VALUES('catalog_append',1) "
                "ON CONFLICT(name) DO UPDATE SET value=value+1"
            ))
        tx.connection.execute(text("UPDATE revisions SET value=value+1 WHERE name=:n"), {"n": name})
        return self.revision(tx, name)

    def mutate(self, method, path, key, payload, action, authorize=None):
        if not key or len(key) > 128:
            raise PVIError(
                "IDEMPOTENCY_KEY_REQUIRED", "A non-empty Idempotency-Key (max 128) is required", 422
            )
        digest = hashlib.sha256(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()
        with self.write() as tx:
            if authorize:
                authorize(tx)
            old = (
                tx.connection.execute(
                    text("SELECT * FROM operation_receipts WHERE method=:m AND path=:p AND key=:k"),
                    {"m": method, "p": path, "k": key},
                )
                .mappings()
                .first()
            )
            if old:
                if old["request_hash"] != digest:
                    raise PVIError("IDEMPOTENCY_CONFLICT", "Key already used for a different request", 409)
                return old["http_status"], json.loads(old["result_json"])
            status, result = action(tx)
            tx.connection.execute(
                text("""INSERT INTO operation_receipts
                (method,path,key,request_hash,http_status,result_json,created_at)
                VALUES(:m,:p,:k,:h,:s,:r,:t)"""),
                {
                    "m": method,
                    "p": path,
                    "k": key,
                    "h": digest,
                    "s": status,
                    "r": json.dumps(result, ensure_ascii=False, allow_nan=False),
                    "t": now(),
                },
            )
            return status, result

    def replay(self, method, path, key, payload, authorize=None):
        if not key:
            raise PVIError("IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key is required", 422)
        digest = hashlib.sha256(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()
        with self.read() as tx:
            if authorize:
                authorize(tx)
            old = (
                tx.connection.execute(
                    text("SELECT * FROM operation_receipts WHERE method=:m AND path=:p AND key=:k"),
                    {"m": method, "p": path, "k": key},
                )
                .mappings()
                .first()
            )
        if not old:
            return None
        if old["request_hash"] != digest:
            raise PVIError("IDEMPOTENCY_CONFLICT", "Key already used for a different request", 409)
        return old["http_status"], json.loads(old["result_json"])

    def resolve(self, method, path, key, authorize=None):
        with self.read() as tx:
            if authorize:
                authorize(tx)
            row = (
                tx.connection.execute(
                    text(
                        "SELECT http_status,result_json FROM operation_receipts "
                        "WHERE method=:m AND path=:p AND key=:k"
                    ),
                    {"m": method, "p": path, "k": key},
                )
                .mappings()
                .first()
            )
        return (
            {"state": "FOUND", "http_status": row["http_status"], "result": json.loads(row["result_json"])}
            if row
            else {"state": "NOT_FOUND"}
        )

    def begin_epoch(self):
        epoch = uid()
        with self.write() as tx:
            tx.connection.execute(
                text(
                    "INSERT INTO app_state(name,value) VALUES('boot_epoch',:e) "
                    "ON CONFLICT(name) DO UPDATE SET value=:e"
                ),
                {"e": epoch},
            )
            tx.connection.execute(text("DELETE FROM runtime_instances"))
            tx.connection.execute(
                text(
                    "INSERT INTO app_state(name,value) VALUES('worker_online','0') "
                    "ON CONFLICT(name) DO UPDATE SET value='0'"
                )
            )
            self.bump(tx, "capability")
        return epoch

    def epoch(self, tx=None):
        if tx is not None:
            return tx.connection.execute(text("SELECT value FROM app_state WHERE name='boot_epoch'")).scalar()
        with self.read() as own:
            return self.epoch(own)

    def touch_runtime(self, role, identity, epoch, config_hash):
        with self.write() as tx:
            active = tx.connection.execute(
                text("SELECT value FROM app_state WHERE name='boot_epoch'")
            ).scalar()
            if active != epoch:
                raise PVIError("RUNTIME_MISMATCH", "Runtime epoch changed", 503)
            if role == "worker":
                prior = tx.connection.exec_driver_sql(
                    "SELECT instance_id,heartbeat_at FROM runtime_instances WHERE role='worker'"
                ).first()
                if not prior or prior[0] != identity or time.time() - prior[1] >= 60:
                    tx.connection.exec_driver_sql("INSERT OR REPLACE INTO app_state VALUES('tag-worker-active-since',?)", (now(),))
            tx.connection.execute(
                text("""INSERT INTO runtime_instances VALUES(:r,:i,:e,:t,'0.1.0',:h)
              ON CONFLICT(role) DO UPDATE SET instance_id=:i,boot_epoch=:e,heartbeat_at=:t,config_hash=:h,build_id='0.1.0'"""),
                {"r": role, "i": identity, "e": epoch, "t": time.time(), "h": config_hash},
            )
            stamp = tx.connection.execute(
                text("SELECT heartbeat_at FROM runtime_instances WHERE role='worker' AND boot_epoch=:e"),
                {"e": epoch},
            ).scalar()
            online = "1" if stamp is not None and time.time() - stamp < 60 else "0"
            previous = tx.connection.execute(
                text("SELECT value FROM app_state WHERE name='worker_online'")
            ).scalar()
            if online != previous:
                tx.connection.execute(
                    text(
                        "INSERT INTO app_state(name,value) VALUES('worker_online',:o) ON CONFLICT(name) DO UPDATE SET value=:o"
                    ),
                    {"o": online},
                )
                self.bump(tx, "capability")

    def worker_online(self):
        with self.read() as tx:
            stamp = tx.connection.execute(
                text(
                    "SELECT heartbeat_at FROM runtime_instances WHERE role='worker' "
                    "AND boot_epoch=(SELECT value FROM app_state WHERE name='boot_epoch')"
                )
            ).scalar()
        return stamp is not None and time.time() - stamp < 60

    def retire_runtime(self, role, epoch, identity=None):
        """Remove only the matching generation/owner; a dead process cannot stay online."""
        with self.write() as tx:
            if self.epoch(tx) != epoch:
                return
            result = tx.connection.execute(
                text(
                    "DELETE FROM runtime_instances WHERE role=:role AND boot_epoch=:epoch "
                    "AND (:identity IS NULL OR instance_id=:identity)"
                ),
                {"role": role, "epoch": epoch, "identity": identity},
            )
            if role == "worker" and result.rowcount:
                tx.connection.execute(text("UPDATE app_state SET value='0' WHERE name='worker_online'"))
                self.bump(tx, "capability")
