"""Restore a checkpoint-aware backup into a separate directory readable by 0036."""

import argparse
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from pvi_core.kernel.tag_types import require
from pvi_core.platform.adapters.database import Database
from pvi_core.platform.adapters.maintenance import restore
from pvi_core.platform.config import Settings
from pvi_core.taxonomy.adapters.source_checkpoints import REVISION
from services.desktop.runtime_controller import offline


def export_0036(archive, target):
    # restore verifies the manifest and requires a new or empty destination.
    result = restore(archive, target)
    store = Database(target)
    try:
        with offline(Settings(data_dir=target)), store.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                require(
                    conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION,
                    "SCHEMA_MISMATCH",
                )
                cfg = Config()
                cfg.set_main_option(
                    "script_location", str(Path(__file__).resolve().parents[1] / "migrations")
                )
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, "0036_source_input_page_pool")
                require(conn.exec_driver_sql("PRAGMA foreign_key_check").first() is None, "BACKUP_CORRUPT")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    finally:
        store.engine.dispose()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    print(export_0036(args.archive.resolve(), args.target.resolve()))
