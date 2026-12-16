"""Identify unfinished assignments from terminal collection-bound source runs."""

import json

from pvi_core.kernel.tag_types import checked
from pvi_core.kernel.types import PVIError

RECOVERY_KEY = "tag-run-recovered:"
MODEL_RUN_FAILURES = (
    "MODEL_PROCESS_EXITED", "MODEL_PROCESS_UNAVAILABLE", "MODEL_GPU_PRESSURE",
    "PREDICTOR_UNAVAILABLE", "MODEL_MANIFEST_CHANGED", "MODEL_MANIFEST_INVALID",
    "MODEL_RUNTIME_MISMATCH",
    "MANUAL_REPLAN_REQUIRED", "TAG_ITEMS_FAILED",
)


def cancelled_owners(tx, library_id, member, context, assets):
    """Return unambiguous historical owners for the exact images on one page."""
    if not assets:
        return {}
    wanted = {a["asset_id"]: a["sha256"] for a in assets}
    owners = {}
    ambiguous = set()
    # Stream all candidates, including later manual successors. Superseded runs
    # contribute edges to the ownership chain, never another eligible owner.
    rows = tx.connection.exec_driver_sql(
        """SELECT r.run_id,r.job_id,r.manifest_json,r.checksum,
                  json_extract(j.payload_json,'$.payload_version'), json_extract(j.error_json,'$.code')
           FROM jobs j CROSS JOIN tag_prediction_runs r USING(job_id)
           WHERE j.kind='workflows.tags.predict' AND r.profile_id=?
             AND (j.state='CANCELLED' OR (j.state IN ('FAILED','PARTIAL')
                  AND json_extract(j.error_json,'$.code') IN (SELECT value FROM json_each(?))))
             AND json_extract(j.payload_json,'$.payload_version') IN (2,3)
             AND json_extract(j.payload_json,'$.run_id')=r.run_id""",
        (member["profile_id"], json.dumps(MODEL_RUN_FAILURES)),
    )
    for run, job, raw, digest, version, code in rows:
        try:
            manifest = checked(raw, digest)
            if (
                manifest["format_version"] != version
                or manifest["fingerprint"] != member["fingerprint"]
                or manifest["profile_id"] != member["profile_id"]
                or manifest["library_ids"] != [library_id]
                or manifest.get("scope_handoff_id")
            ):
                continue
            guard = manifest.get("manual_missing", {})
            if version == 2 and manifest.get("publication_context") != {
                key: context[key] for key in ("source_set_id", "activation_revision")
            }:
                continue
            if version == 3 and (guard.get("library_id") != library_id or guard.get("context") != context):
                continue
            for asset in manifest["assets"]:
                aid = asset["asset_id"]
                if aid not in wanted or aid in guard.get("recovered_runs", {}):
                    continue
                if aid in owners or asset["sha256"] != wanted[aid]:
                    ambiguous.add(aid)
                    continue
                owner = _last_cancelled(tx, run, job, aid, wanted[aid], library_id, member, context, version, code)
                if owner:
                    owners[aid] = owner
                else:
                    ambiguous.add(aid)
        except (PVIError, KeyError, TypeError, ValueError):
            return {}
    return {aid: run for aid, run in owners.items() if aid not in ambiguous}


def _last_cancelled(tx, run, job, aid, sha, library_id, member, context, version, code):
    query = tx.connection.exec_driver_sql
    revision = query(
        """SELECT revision FROM tag_prediction_assignments WHERE profile_id=? AND asset_id=?
           AND state='PENDING' AND prediction_id IS NULL""",
        (member["profile_id"], aid),
    ).scalar()
    if not revision:
        return None
    visited = set()
    while run not in visited:
        visited.add(run)
        item = query(
            "SELECT state,error_code,asset_id FROM job_items WHERE job_id=? AND item_key=?", (job, aid)
        ).first()
        # A v3 selection guard can reject the item before any prediction is bound.
        # Only a new, fully revalidated selection may take over this exact receipt.
        if code == "TAG_ITEMS_FAILED":
            if version != 3 or item != ("FAILED", "SELECTION_STALE", aid):
                return None
        elif item:
            return None
        successor = query(
            "SELECT value FROM app_state WHERE name=?", (f"{RECOVERY_KEY}{run}:{aid}",)
        ).scalar()
        if not successor:
            return run if len(visited) == revision else None
        row = query(
            """SELECT r.job_id,r.manifest_json,r.checksum,json_extract(j.error_json,'$.code')
               FROM tag_prediction_runs r JOIN jobs j USING(job_id)
               WHERE r.run_id=? AND r.profile_id=?
               AND (j.state='CANCELLED' OR (j.state IN ('FAILED','PARTIAL')
                    AND json_extract(j.error_json,'$.code') IN (SELECT value FROM json_each(?))))
               AND j.kind='workflows.tags.predict' AND json_extract(j.payload_json,'$.run_id')=r.run_id
               AND json_extract(j.payload_json,'$.payload_version')=3""",
            (successor, member["profile_id"], json.dumps(MODEL_RUN_FAILURES)),
        ).first()
        if not row:
            return None
        job, raw, digest, code = row
        version = 3
        frozen = checked(raw, digest)
        guard = frozen["manual_missing"]
        if (
            frozen["format_version"] != 3
            or frozen["profile_id"] != member["profile_id"]
            or frozen["fingerprint"] != member["fingerprint"]
            or frozen["library_ids"] != [library_id]
            or guard["library_id"] != library_id
            or guard["context"] != context
            or guard.get("recovered_runs", {}).get(aid, run) != run
            or [a["sha256"] for a in frozen["assets"] if a["asset_id"] == aid] != [sha]
        ):
            return None
        run = successor
    return None
