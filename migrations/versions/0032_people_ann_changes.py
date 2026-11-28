"""Record observation changes since an immutable people index was built."""

from alembic import op

revision = "0032_people_ann_changes"
down_revision = "0031_source_input_pages"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "CREATE TABLE people_face_changes(seq INTEGER PRIMARY KEY AUTOINCREMENT,face_id TEXT NOT NULL)"
    )
    for action, row in (("INSERT", "new"), ("DELETE", "old")):
        op.execute(
            f"CREATE TRIGGER people_face_changes_{action.lower()} AFTER {action} ON people_faces "
            f"BEGIN INSERT INTO people_face_changes(face_id) VALUES({row}.id); END"
        )
    op.execute(
        "CREATE TRIGGER people_face_changes_update AFTER UPDATE OF id,asset_id,feature ON people_faces "
        "WHEN old.id IS NOT new.id OR old.asset_id IS NOT new.asset_id OR old.feature IS NOT new.feature "
        "BEGIN INSERT INTO people_face_changes(face_id) VALUES(old.id); "
        "INSERT INTO people_face_changes(face_id) SELECT new.id WHERE new.id IS NOT old.id; END"
    )


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup")
