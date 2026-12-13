"""Validate frozen device selection and completed-item receipt closure."""

import sqlite3
from contextlib import closing

from pvi_core.kernel import pixai_compat
from pvi_core.kernel.execution_recipes import validate_device_state
from pvi_core.kernel.tag_types import checked
from pvi_core.kernel.types import PVIError


def validate_device_runs(path):
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "tag_prediction_runs" not in tables:
                return
            managed = {
                row["run_id"]: row
                for row in db.execute(
                    "SELECT * FROM tag_prediction_runs WHERE json_type(manifest_json,'$.device_execution') IS NOT NULL"
                )
            }
            if "tag_run_device_state" not in tables:
                if managed:
                    raise ValueError("device state table missing")
                return
            states = {row["run_id"]: dict(row) for row in db.execute("SELECT * FROM tag_run_device_state")}
            if managed.keys() != states.keys():
                raise ValueError("device run/state mismatch")
            for rid, row in managed.items():
                frozen = checked(row["manifest_json"], row["checksum"])
                state = states[rid]
                validate_device_state(frozen, state)
                recipes = frozen["device_execution"]["recipes"]
                for key, recipe in recipes.items():
                    value = db.execute(
                        "SELECT recipe_json FROM tag_execution_recipes WHERE execution_recipe_id=? AND fingerprint=?",
                        (recipe, frozen["fingerprint"]),
                    ).fetchone()
                    if not value or checked(value[0], recipe)["device"] != (
                        "cpu" if key == "cpu" else "cuda:0"
                    ):
                        raise ValueError("unregistered or mismatched run recipe")
                assets = {a["asset_id"]: a["sha256"] for a in frozen["assets"]}
                completed = {
                    item[0]
                    for item in db.execute(
                        "SELECT asset_id FROM job_items WHERE job_id=? AND state='SUCCEEDED'",
                        (row["job_id"],),
                    )
                }
                refs = db.execute(
                    """SELECT r.asset_id AS expected_asset,p.*
                    FROM tag_run_prediction_refs r JOIN tag_prediction_artifacts p USING(prediction_id)
                    WHERE r.run_id=?""",
                    (rid,),
                ).fetchall()
                if completed != {ref["expected_asset"] for ref in refs}:
                    raise ValueError("run prediction receipt mismatch")
                for ref in refs:
                    if (
                        ref["asset_id"] != ref["expected_asset"]
                        or ref["asset_sha256"] != assets.get(ref["asset_id"])
                        or ref["fingerprint"] != frozen["fingerprint"]
                        or not any(pixai_compat.accepts(frozen["fingerprint"], r, ref["execution_recipe_id"])
                                   for r in recipes.values())
                    ):
                        raise ValueError("execution reference ownership mismatch")
    except (ValueError, TypeError, KeyError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "Invalid prediction device state or run reference", 409) from exc
