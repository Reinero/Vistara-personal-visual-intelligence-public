"""Per-collection opt-ins and the durable handoff from completed catalog scans."""

import json

from sqlalchemy import text

from pvi_core.kernel.tag_types import require

OPTIONS = ("auto_tags", "auto_people")
FOLLOWUP = "workflows.collection_followup"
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
    policy = options(tx, job["library_id"])
    if any(policy.values()):
        jobs.submit_collection_followup(tx, {"library_id": job["library_id"], "ingest_id": job["job_id"], **policy})
