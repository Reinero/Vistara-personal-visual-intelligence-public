"""Track frozen input and profile assignment mutations across transaction boundaries."""

from alembic import op

revision = "0033_source_input_revision"
down_revision = "0032_people_ann_changes"


def upgrade():
    op.execute("ALTER TABLE tag_source_builds ADD COLUMN input_revision INTEGER NOT NULL DEFAULT 0")
    for operation, ids in (("INSERT", "new.build_id"), ("UPDATE", "old.build_id,new.build_id"),
                           ("DELETE", "old.build_id")):
        op.execute(
            f"CREATE TRIGGER tag_source_input_revision_{operation.lower()} AFTER {operation} "
            "ON tag_source_input_pages BEGIN UPDATE tag_source_builds SET input_revision=input_revision+1 "
            f"WHERE build_id IN ({ids}); END"
        )
    op.execute("CREATE TABLE tag_assignment_integrity("
               "profile_id TEXT PRIMARY KEY REFERENCES tag_prediction_profiles ON DELETE CASCADE,"
               "revision INTEGER NOT NULL) WITHOUT ROWID")
    for operation, rows in (("INSERT", ("new",)), ("UPDATE", ("old", "new")), ("DELETE", ("old",))):
        updates = " ".join(
            f"INSERT INTO tag_assignment_integrity VALUES({row}.profile_id,1) "
            "ON CONFLICT(profile_id) DO UPDATE SET revision=revision+1;"
            for row in rows
        )
        op.execute(f"CREATE TRIGGER tag_assignment_integrity_{operation.lower()} AFTER {operation} "
                   f"ON tag_prediction_assignments BEGIN {updates} END")


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup")
