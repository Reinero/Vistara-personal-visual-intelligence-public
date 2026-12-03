"""Per-collection opt-ins and the durable handoff from completed catalog scans."""

import json

from sqlalchemy import text

from pvi_core.jobs.public import COLLECTION_FOLLOWUP
from pvi_core.kernel.tag_types import require

OPTIONS = ("auto_tags", "auto_people")
PREFIX = "collection-automation:"


def options(tx, library_id):
    raw = tx.connection.execute(
        text("SELECT value FROM app_state WHERE name=:name"), {"name": PREFIX + library_id}
    ).scalar()
    return json.loads(raw) if raw else dict.fromkeys(OPTIONS, False)


def with_options(tx, libraries):
    configured = {
        name.removeprefix(PREFIX): json.loads(raw)
        for name, raw in tx.connection.execute(
            text("SELECT name,value FROM app_state WHERE name LIKE :prefix"), {"prefix": PREFIX + "%"}
        )
    }
    return [row | configured.get(row["library_id"], {}) for row in libraries]


def set_options(c, tx, library, new):
    library_id = library["library_id"]
    require(not library["retired_at"], "LIBRARY_RETIRED")
    if options(tx, library_id) != new:
        tx.connection.execute(
            text("INSERT OR REPLACE INTO app_state(name,value) VALUES(:name,:value)"),
            {"name": PREFIX + library_id, "value": json.dumps(new, sort_keys=True)},
        )
        tx.connection.execute(
            text("UPDATE libraries SET revision=revision+1 WHERE library_id=:id"), {"id": library_id}
        )
        c.store.audit(tx, "libraries.automation", library_id, new)
    return c.assets.library(tx, library_id) | new


def finish_catalog(jobs, tx, job, outcome, counts):
    jobs.finish(tx, job["job_id"], job["lease_token"], outcome)
    if outcome not in {"SUCCEEDED", "PARTIAL"} or not counts.get("succeeded"):
        return
    if job["payload"].get("digikam_materialize") or (
        job["payload"].get("changes") is not None and tx.connection.execute(
            text("SELECT 1 FROM digikam_import_sources WHERE library_id=:lib"), {"lib": job["library_id"]}
        ).scalar()
    ):
        return
    policy = options(tx, job["library_id"])
    if any(policy.values()):
        jobs.submit_collection_followup(tx, {"library_id": job["library_id"], "ingest_id": job["job_id"], **policy})


def tag_preflight_failed(error):
    return error.get("tag_stage") == "preflight" or (
        "tag_stage" not in error and error.get("code") == "MODEL_PROCESS_UNAVAILABLE"
    )


def retry_tag_followup(c, tx, job_id):
    previous = c.jobs.get(tx, job_id)
    require(previous["kind"] == COLLECTION_FOLLOWUP and previous["state"] in {"PARTIAL", "FAILED"}
            and previous["payload"].get("auto_tags") and tag_preflight_failed(previous["error"] or {}),
            "TAG_RETRY_UNAVAILABLE", "此任务没有可重试的打标预检。", 409)
    child = tx.connection.execute(text("""
        SELECT job_id FROM jobs WHERE retry_of=:id AND kind=:kind ORDER BY rowid DESC LIMIT 1
    """), {"id": job_id, "kind": COLLECTION_FOLLOWUP}).scalar()
    if child:
        return {"job_id": child, "state": c.jobs.get(tx, child)["state"]}

    payload = previous["payload"]
    library = c.assets.library(tx, payload["library_id"])
    require(library["enabled"] and not library["retired_at"] and options(tx, library["library_id"])["auto_tags"],
            "TAG_RETRY_UNAVAILABLE", "请先启用该合集及其自动打标。", 409)
    source = c.jobs.get(tx, payload["ingest_id"])
    require(source["kind"] == "workflows.library_ingest" and source["library_id"] == library["library_id"]
            and source["state"] in {"SUCCEEDED", "PARTIAL"},
            "TAG_RETRY_UNAVAILABLE", "找不到本批已完成的入库任务。", 409)
    job = c.jobs.submit_collection_followup(tx, {
        "library_id": library["library_id"], "ingest_id": source["job_id"],
        "auto_tags": True, "auto_people": False,
        "tag_after": previous["checkpoint"].get("tag_after", payload.get("tag_after", "")),
    }, retry_of=job_id)
    return {"job_id": job["job_id"], "state": job["state"]}
