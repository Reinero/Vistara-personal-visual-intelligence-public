"""One explicit paused-worker permit, scoped to a live worker instance and an existing owner."""

import json
import time
from pathlib import Path

from pvi_core.jobs.public import SCOPE_PREPARE, SCOPED_INGEST
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import path_key

KEY = "paused-worker-permit"
OP = "workflows.tags.collection_complete"
LIVE = {"QUEUED", "RUNNING"}


def clear(tx):
    tx.connection.exec_driver_sql("DELETE FROM app_state WHERE name=?", (KEY,))


def current(tx, epoch):
    row = tx.connection.exec_driver_sql(
        """
        SELECT s.value,w.instance_id,w.heartbeat_at FROM app_state s
        JOIN runtime_instances w ON w.role='worker' AND w.boot_epoch=?
        WHERE s.name=? AND EXISTS(SELECT 1 FROM app_state WHERE name='background-paused')
    """,
        (epoch, KEY),
    ).first()
    if not row or row.heartbeat_at < time.time() - 60:
        return None
    try:
        data = json.loads(row.value)
        seal = data.pop("checksum")
        if (
            seal == checksum(data)
            and data["epoch"] == epoch
            and data["worker"] == row.instance_id
            and time.time() < data["expires"]
        ):
            return data
    except (TypeError, ValueError, KeyError, AttributeError):
        pass
    return None


def clear_root(tx, identity):
    tx.connection.exec_driver_sql(
        """
        DELETE FROM app_state WHERE name=? AND CASE WHEN json_valid(value) THEN json_extract(value,'$.root') END=?
    """,
        (KEY, identity),
    )


def file_selection(tx, job, stage):
    if (
        stage == "prepare_files"
        and job["kind"] == SCOPE_PREPARE
        and job["payload"].get("payload_version") == 1
        and "tag_context" not in job["payload"]
    ):
        row = tx.connection.exec_driver_sql(
            """
            SELECT selection_json,NULL FROM ingest_preparations WHERE job_id=? AND preparation_id=? AND library_id=?
        """,
            (job["job_id"], job["payload"]["preparation_id"], job["library_id"]),
        ).first()
    elif stage == "import_only" and job["kind"] == SCOPED_INGEST:
        row = tx.connection.exec_driver_sql(
            """
            SELECT p.selection_json,b.input_manifest_hash FROM ingest_batches b JOIN ingest_preparations p USING(preparation_id)
            JOIN ingest_attempts a ON a.attempt_id=b.current_attempt_id AND a.batch_id=b.batch_id
            WHERE a.job_id=? AND b.batch_id=? AND p.library_id=? AND b.mode='IMPORT_ONLY'
            AND NOT EXISTS(SELECT 1 FROM ingest_tag_intents i WHERE i.batch_id=b.batch_id)
            AND NOT EXISTS(SELECT 1 FROM people_imports i WHERE i.batch_id=b.batch_id)
        """,
            (job["job_id"], job["payload"]["batch_id"], job["library_id"]),
        ).first()
    else:
        return None
    if not row:
        return None
    selection = json.loads(row[0])
    nodes = selection["include"]
    if not nodes or selection["exclude"] or any(n["kind"] != "FILE" or n.get("recursive") for n in nodes):
        return None
    return sorted(n["relative_path"] for n in nodes), row[1]


def eligible(jobs, tx, permit):
    """Return only candidates proved by the owner row and its atomic child/run or build link."""
    try:
        return _owned_jobs(jobs, tx, permit)
    except (ValueError, KeyError, TypeError, PVIError):
        return []


def _owned_jobs(jobs, tx, permit):
    if not tx.connection.exec_driver_sql("SELECT 1 FROM jobs WHERE job_id=?", (permit["root"],)).scalar():
        return []
    root = jobs.get(tx, permit["root"])
    if root["state"] not in LIVE or root["cancel_requested"]:
        return []
    stage = permit["stage"]
    if stage in {"prepare_files", "import_only"}:
        proof = file_selection(tx, root, stage)
        return [root["job_id"]] if proof and proof == (permit["files"], permit["manifest_hash"]) else []
    if root["kind"] != OP:
        return []
    cp = root["checkpoint"]
    phase = cp.get("phase", "PLAN")
    if stage == "tags":
        if phase not in {"PLAN", "VERIFY", "REVIEW", "COVERED", "NO_WORK", "PARTIAL", "INTERRUPTED"}:
            return []
    elif stage == "publish":
        if (
            phase not in {"SUBMIT", "PUBLISHING", "CONFIRM_COVERAGE", "COVERED", "PARTIAL"}
            or not permit["approval"]
            or cp.get("approval") != permit["approval"]
            or cp.get("review", {}).get("review") != permit["approval"]
        ):
            return []
    else:
        return []
    ids = [root["job_id"]]
    for child in cp.get("waiting_job_ids", []):
        link = tx.connection.exec_driver_sql(
            "SELECT details_json FROM job_items WHERE job_id=? AND item_key=? AND state='SUCCEEDED'",
            (root["job_id"], "child:" + child),
        ).scalar()
        if not link:
            continue
        detail = json.loads(link)
        if detail.get("job_id") != child:
            continue
        if stage == "tags":
            match = tx.connection.exec_driver_sql(
                """
                SELECT 1 FROM jobs j JOIN tag_prediction_runs r ON r.job_id=j.job_id
                WHERE j.job_id=? AND j.kind='workflows.tags.predict' AND json_extract(j.payload_json,'$.payload_version')=3
                AND r.run_id=? AND r.run_id=json_extract(j.payload_json,'$.run_id')
                AND CASE WHEN json_valid(r.manifest_json) THEN json_extract(r.manifest_json,'$.manual_missing.library_id') END=? AND r.profile_id=?
            """,
                (
                    child,
                    detail.get("run_id"),
                    root["payload"]["library_id"],
                    next(
                        (
                            m["profile_id"]
                            for m in root["payload"]["context"]["members"]
                            if m["source_id"] == detail.get("source_id")
                        ),
                        None,
                    ),
                ),
            ).scalar()
        else:
            match = (
                cp.get("publication_job") == child
                and tx.connection.exec_driver_sql(
                    """
                SELECT 1 FROM jobs j JOIN tag_source_builds b ON b.job_id=j.job_id
                WHERE j.job_id=? AND j.kind='workflows.tags.source_set_build' AND b.build_id=?
                AND json_extract(j.payload_json,'$.purpose')='manual_tag_review'
                AND json_extract(j.payload_json,'$.review_token')=?
            """,
                    (child, detail.get("build_id"), permit["approval"]),
                ).scalar()
            )
        if match:
            ids.append(child)
    return ids


def confirm_import_members(tx, library, batch):
    # Collection-wide planning is safe for this sample only when its registered files
    # exactly equal the successful file bindings from the explicitly selected batch.
    row = tx.connection.exec_driver_sql(
        """
        SELECT b.state,p.selection_json FROM ingest_batches b JOIN ingest_preparations p USING(preparation_id)
        WHERE b.batch_id=? AND p.library_id=? AND b.mode='IMPORT_ONLY' AND b.result_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM ingest_tag_intents WHERE batch_id=b.batch_id)
    """,
        (batch, library),
    ).first()
    require(row and row[0] == "SUCCEEDED", "SAMPLE_BATCH_NOT_READY")
    nodes = json.loads(row[1])["include"]
    require(
        nodes and all(n["kind"] == "FILE" and not n.get("recursive") for n in nodes), "SAMPLE_SCOPE_CHANGED"
    )
    # At most 200 selection nodes; the extra row detects any unselected path.
    paths = tx.connection.exec_driver_sql(
        """
        SELECT f.normalized_path,f.asset_id,i.item_id FROM asset_files f
        LEFT JOIN assets a ON a.asset_id=f.asset_id AND a.retired_at IS NULL
        LEFT JOIN ingest_items i ON i.file_id=f.file_id AND i.asset_id=f.asset_id AND i.sha256=a.sha256
            AND i.batch_id=? AND i.state='SUCCEEDED' AND f.status='AVAILABLE'
        WHERE f.library_id=? LIMIT 201
    """,
        (batch, library),
    ).all()
    root = Path(
        tx.connection.exec_driver_sql(
            "SELECT root FROM libraries WHERE library_id=?", (library,)
        ).scalar_one()
    )
    expected = {path_key(root / n["relative_path"]) for n in nodes}
    require(
        len(paths) == len(expected) == len(nodes)
        and all(r.item_id is not None for r in paths)
        and {r.normalized_path for r in paths} == expected,
        "SAMPLE_SCOPE_CHANGED",
    )
    return {"paths": len(paths), "assets": len({r.asset_id for r in paths})}


def grant(jobs, tx, root, stage, seconds, files, manifest_hash, approval, batch=None):
    require(jobs.background_paused(tx), "BACKGROUND_NOT_PAUSED")
    epoch = jobs.store.epoch(tx)
    worker = tx.connection.exec_driver_sql(
        "SELECT instance_id FROM runtime_instances WHERE role='worker' AND boot_epoch=? AND heartbeat_at>?",
        (epoch, time.time() - 60),
    ).scalar()
    require(worker, "WORKER_OFFLINE")
    permit = dict(
        root=root,
        stage=stage,
        worker=worker,
        epoch=epoch,
        expires=time.time() + seconds,
        files=sorted(files),
        manifest_hash=manifest_hash,
        approval=approval,
        id=uid(),
        batch=batch,
    )
    require(root in eligible(jobs, tx, permit), "PAUSED_SCOPE_UNVERIFIED")
    if batch:
        require(stage in {"tags", "publish"}, "PAUSED_SCOPE_UNVERIFIED")
        job = jobs.get(tx, root)
        require(job["payload"]["catalog"] == jobs.store.revision(tx), "SELECTION_STALE")
        permit["sample"] = confirm_import_members(tx, job["payload"]["library_id"], batch)
    prior = current(tx, epoch)
    if prior and eligible(jobs, tx, prior):
        require(
            all(
                prior[k] == permit[k]
                for k in ("root", "stage", "files", "manifest_hash", "approval", "batch")
            ),
            "PAUSED_PERMIT_BUSY",
        )
        return prior
    tx.connection.exec_driver_sql(
        "INSERT OR REPLACE INTO app_state VALUES(?,?)",
        (KEY, json.dumps(permit | {"checksum": checksum(permit)})),
    )
    jobs.store.audit(tx, "jobs.paused_permit", root, {"stage": stage, "expires": permit["expires"]})
    return permit
