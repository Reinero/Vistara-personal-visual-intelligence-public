"""Scoped correction ledger; preserve every original event field."""

import json

from alembic import op

revision = "0016_source_corrections"
down_revision = "0015_source_publication"


def verify(condition):
    if not condition:
        raise ValueError("Invalid legacy correction ledger")


def upgrade():
    db = op.get_bind()
    rows = [dict(r) for r in db.exec_driver_sql("SELECT * FROM tag_correction_events").mappings()]
    stacks, revisions = {}, {}
    try:
        for row in sorted(rows, key=lambda r: (r["asset_id"], r["target_key"], r["revision"])):
            target = json.loads(row["target_key"])
            verify(
                isinstance(target, dict)
                and set(target)
                in (
                    {"concept_id"},
                    {"namespace", "raw_category", "raw_tag"},
                )
            )
            verify(all(isinstance(v, str) and v for v in target.values()))
            key = (row["asset_id"], row["target_key"])
            verify(type(row["revision"]) is int and row["revision"] == revisions.get(key, 0) + 1)
            revisions[key] = row["revision"]
            verify(row["lane"] in {"confirmed", "suppression"})
            stack = stacks.setdefault((*key, row["lane"]), [])
            if row["action"] == "RETRACT":
                verify(stack and stack[-1] == row["target_event_id"])
                stack.pop()
            else:
                verify(
                    row["action"] in {"ADD_CONFIRMED", "SUPPRESS_PREDICTION"}
                    and row["target_event_id"] is None
                )
                verify(row["lane"] == ("confirmed" if row["action"] == "ADD_CONFIRMED" else "suppression"))
                verify(row["lane"] != "confirmed" or set(target) == {"concept_id"})
                stack.append(row["event_id"])
    except (AssertionError, ValueError, TypeError, KeyError) as exc:
        raise RuntimeError("SOURCE_CORRECTION_MIGRATION_INVALID") from exc
    op.execute(
        "CREATE TABLE tag_correction_events_new(event_id TEXT PRIMARY KEY,asset_id TEXT NOT NULL REFERENCES assets,target_key TEXT NOT NULL,action TEXT NOT NULL,lane TEXT NOT NULL,target_event_id TEXT REFERENCES tag_correction_events_new,revision INTEGER NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL,event_format_version INTEGER NOT NULL DEFAULT 1,scope_key TEXT NOT NULL,scope TEXT NOT NULL,model_source_id TEXT REFERENCES tag_model_sources,context_kind TEXT,expected_profile_id TEXT REFERENCES tag_prediction_profiles,expected_source_set_id TEXT REFERENCES tag_source_sets,UNIQUE(asset_id,scope_key,target_key,revision))"
    )
    # Defer self-parent references until the full lossless copy has completed.
    op.execute("PRAGMA defer_foreign_keys=ON")
    from sqlalchemy import text

    for row in rows:
        target = json.loads(row["target_key"])
        scope = "GLOBAL" if set(target) == {"concept_id"} else "LEGACY_NAMESPACE"
        values = {**row, "scope": scope, "scope_key": scope}
        db.execute(
            text(
                "INSERT INTO tag_correction_events_new ("
                + ",".join(values)
                + ") VALUES ("
                + ",".join(":" + k for k in values)
                + ")"
            ),
            values,
        )
    op.execute("DROP TABLE tag_correction_events")
    op.execute("ALTER TABLE tag_correction_events_new RENAME TO tag_correction_events")
    op.execute(
        "CREATE INDEX tag_correction_target ON tag_correction_events(asset_id,scope_key,target_key,revision)"
    )
    op.execute("ALTER TABLE tag_review_feedback ADD COLUMN review_context_version INTEGER NOT NULL DEFAULT 1")
    op.execute("ALTER TABLE tag_review_feedback ADD COLUMN sources_json TEXT")
    op.execute("ALTER TABLE tag_review_feedback ADD COLUMN source_set_id TEXT REFERENCES tag_source_sets")
    if db.exec_driver_sql("PRAGMA foreign_key_check").fetchall():
        raise RuntimeError("Invalid scoped correction references")


def downgrade():
    raise RuntimeError("Restore a verified backup")
