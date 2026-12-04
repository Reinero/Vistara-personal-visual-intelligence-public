import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from alembic import command
from alembic.config import Config

from pvi_core.platform.adapters.database import Database
from pvi_core.platform.config import WORKSPACE


def legacy_schema(tmp_path):
    db = Database(tmp_path / "released-schema")
    db.path.parent.mkdir(parents=True)
    config = Config()
    config.set_main_option("script_location", str(WORKSPACE / "migrations"))
    with db.engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        config.attributes["connection"] = connection
        command.upgrade(config, "0024_manual_albums")
        ddl = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name='tag_prediction_artifacts'"
        ).scalar_one()
        connection.commit()
    db.engine.dispose()
    return ddl


def restore_empty_people_0045(config, connection):
    """Recreate an empty historical people schema in a test fixture."""
    if connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "0046_people_distance_rows":
        # This fixture has no people results, so restore the empty 0045 table
        # before replaying existing historical downgrades.
        for table in ("people_faces", "people_distance_rows"):
            assert connection.exec_driver_sql(f"SELECT 1 FROM {table} LIMIT 1").first() is None
        for table in ("people_index", "people_distance_base"):
            assert connection.exec_driver_sql(f"SELECT length(distances) FROM {table}").scalar_one() == 0
        connection.exec_driver_sql("DROP TABLE people_distance_rows")
        connection.exec_driver_sql("DROP TABLE people_index")
        connection.exec_driver_sql("ALTER TABLE people_distance_base RENAME TO people_index")
        command.stamp(config, "0045_digikam_comments")


def revert_fixture_prediction_table(store, ddl=None):
    """Transplant the released table definition into a synthetic populated fixture."""
    if ddl is None:
        with TemporaryDirectory() as root:
            ddl = legacy_schema(Path(root))
    # Use the released down-conversion for persisted checkpoint manifests.
    # The subsequent synthetic rewrite models an installation predating the page pool.
    config = Config()
    config.set_main_option("script_location", str(WORKSPACE / "migrations"))
    with store.engine.connect() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        config.attributes["connection"] = connection
        restore_empty_people_0045(config, connection)
        command.downgrade(config, "0036_source_input_page_pool")
        connection.commit()
    store.engine.dispose()
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        assert not db.execute("SELECT 1 FROM people_face_changes LIMIT 1").fetchone()
        assert not db.execute("SELECT 1 FROM tag_source_input_pages LIMIT 1").fetchone()
        db.execute("DROP TABLE tag_source_input_pages")
        assert not db.execute("SELECT 1 FROM tag_source_input_blobs LIMIT 1").fetchone()
        db.execute("DROP TABLE tag_source_input_blobs")
        db.execute("ALTER TABLE tag_source_builds DROP COLUMN input_revision")
        db.execute("ALTER TABLE tag_source_builds DROP COLUMN input_artifact")
        for operation in ("insert", "update", "delete"):
            db.execute("DROP TRIGGER tag_assignment_integrity_" + operation)
        db.execute("DROP TABLE tag_assignment_integrity")
        for index in ("assets_import_order", "asset_visibility_lookup", "asset_files_available_library"):
            db.execute("DROP INDEX " + index)
        assert not db.execute("SELECT 1 FROM assets WHERE retired_at IS NOT NULL").fetchall()
        assert not db.execute("SELECT 1 FROM libraries WHERE retired_at IS NOT NULL").fetchall()
        db.execute("DROP TABLE collection_lifecycle")
        db.execute("ALTER TABLE libraries DROP COLUMN retired_at")
        db.execute("DROP INDEX assets_current_sha")
        db.execute("ALTER TABLE assets DROP COLUMN retired_at")
        db.execute("CREATE UNIQUE INDEX legacy_fixture_assets_sha ON assets(sha256)")
        for table in ("people_edits", "people_index", "people_faces", "people_scans", "people_imports"):
            db.execute("DROP TABLE " + table)
        db.execute("DROP TABLE people_face_changes")
        db.execute("DROP TABLE tag_user_aliases")
        db.execute("DELETE FROM revisions WHERE name='tag_aliases'")
        db.execute("DROP TABLE tag_run_prediction_refs")
        db.execute("DROP TABLE tag_run_device_state")
        db.execute(
            "CREATE TEMP TABLE prior AS SELECT prediction_id,asset_id,asset_sha256,fingerprint,"
            "output_ref,checksum,label_manifest_hash,created_at FROM tag_prediction_artifacts"
        )
        db.execute("DROP TABLE tag_prediction_artifacts")
        db.execute(ddl)
        db.execute("INSERT INTO tag_prediction_artifacts SELECT * FROM prior")
        db.execute("DROP TABLE tag_execution_recipes")
        db.execute("UPDATE alembic_version SET version_num='0024_manual_albums'")
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
