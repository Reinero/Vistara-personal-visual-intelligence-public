"""Maintain the exact count of visible assets with an enabled, available copy."""

from alembic import op

revision = "0039_home_exact_count"
down_revision = "0038_ingest_failure_details"
branch_labels = None
depends_on = None


def available_copies(asset, extra=""):
    return f"""SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
        WHERE f.asset_id={asset} AND f.status='AVAILABLE' AND l.enabled=1 {extra}"""


def file_delta(row, delta, extra=""):
    return f"""UPDATE catalog_home_count SET total=total+({delta})
        WHERE {row}.status='AVAILABLE'
          AND EXISTS (SELECT 1 FROM libraries WHERE library_id={row}.library_id AND enabled=1)
          AND EXISTS (SELECT 1 FROM asset_visibility WHERE asset_id={row}.asset_id AND hidden=0)
          AND NOT EXISTS ({available_copies(f"{row}.asset_id", extra)});"""


def visibility_delta(row, delta):
    return f"""UPDATE catalog_home_count SET total=total+({delta})
        WHERE {row}.hidden=0 AND EXISTS ({available_copies(f"{row}.asset_id")});"""


def upgrade():
    op.execute("""CREATE TABLE catalog_home_count (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), total INTEGER NOT NULL CHECK(total>=0)
    )""")
    op.execute(f"""INSERT INTO catalog_home_count(singleton,total)
        SELECT 1,count(*) FROM asset_visibility v
        WHERE v.hidden=0 AND EXISTS ({available_copies("v.asset_id")})""")
    other_file = "AND f.file_id<>new.file_id"
    for name, event, guard, body in (
        ("file_insert", "INSERT ON asset_files", "", file_delta("new", 1, other_file)),
        ("file_delete", "DELETE ON asset_files", "", file_delta("old", -1)),
        (
            "file_update", "UPDATE OF asset_id,library_id,status ON asset_files",
            """WHEN old.asset_id IS NOT new.asset_id OR old.library_id IS NOT new.library_id
                 OR old.status IS NOT new.status""",
            file_delta("old", -1, other_file) + file_delta("new", 1, other_file),
        ),
        ("visibility_insert", "INSERT ON asset_visibility", "", visibility_delta("new", 1)),
        ("visibility_delete", "DELETE ON asset_visibility", "", visibility_delta("old", -1)),
        (
            "visibility_update", "UPDATE OF asset_id,hidden ON asset_visibility",
            "WHEN old.asset_id IS NOT new.asset_id OR (old.hidden=0) != (new.hidden=0)",
            visibility_delta("old", -1) + visibility_delta("new", 1),
        ),
    ):
        op.execute(f"CREATE TRIGGER home_count_{name} AFTER {event} {guard} BEGIN {body} END")
    # Only assets with no other enabled copy cross the visibility boundary.
    op.execute(f"""CREATE TRIGGER home_count_library_update AFTER UPDATE OF enabled ON libraries
        WHEN (old.enabled=1) != (new.enabled=1)
        BEGIN
            UPDATE catalog_home_count SET total=total+(CASE WHEN new.enabled=1 THEN 1 ELSE -1 END)*(
                SELECT count(DISTINCT f.asset_id)
                FROM asset_files f JOIN asset_visibility v USING(asset_id)
                WHERE f.library_id=new.library_id AND f.status='AVAILABLE' AND v.hidden=0
                  AND NOT EXISTS ({available_copies("v.asset_id", "AND f.library_id<>new.library_id")})
            );
        END""")


def downgrade():
    for name in ("file_insert", "file_delete", "file_update", "visibility_insert", "visibility_delete",
                 "visibility_update", "library_update"):
        op.execute(f"DROP TRIGGER home_count_{name}")
    op.drop_table("catalog_home_count")
