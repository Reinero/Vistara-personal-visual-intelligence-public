"""Durable publication intent for automatic collection tagging."""

import json
import time

from sqlalchemy import text

from pvi_core.kernel.tag_types import require

KEY = "automatic-tag-publication"
ASSET_START = KEY + ":"
ASSET_END = KEY + ";"
PURPOSE = "collection_tag_publication"
WAIT_SECONDS = 30
PAIR_WAIT_SECONDS = 300
MAX_PAIR_SECONDS = 3600
RETRY_SECONDS = 30
RESULT_THRESHOLD = 2048


def read_pending(tx):
    raw = tx.connection.execute(
        text("SELECT value FROM app_state WHERE name=:name"), {"name": KEY}
    ).scalar()
    return json.loads(raw) if raw else None


def save_pending(tx, value):
    tx.connection.execute(text(
        "INSERT INTO app_state(name,value) VALUES(:name,:value) "
        "ON CONFLICT(name) DO UPDATE SET value=excluded.value"
    ), {"name": KEY, "value": json.dumps(value)})


def _pending_assets(tx, *, through=None):
    args = {"start": ASSET_START, "end": ASSET_END, "through": through}
    condition = "name>=:start AND name<:end"
    if through is not None:
        tx.connection.execute(text(f"DELETE FROM app_state WHERE {condition} AND CAST(value AS INTEGER)<=:through"),
                              args)
        return None
    return tx.connection.execute(text(f"SELECT count(*) FROM app_state WHERE {condition}"), args).scalar_one()


def pending_asset_count(tx, pending):
    return _pending_assets(tx) if pending.get("tracks_all_assets") else None


def record_pending(tx, frozen, revision, *, count=1, recover=False, asset_ids=()):
    context = frozen["publication_context"]
    active = tx.connection.execute(text("""
        SELECT a.source_set_id,a.activation_revision,p.prediction_revision
        FROM tag_source_active a LEFT JOIN tag_projections p USING(projection_id) WHERE a.singleton=1
    """)).mappings().one()
    if not matches_pointer({"context": context}, active):
        return
    pending = read_pending(tx)
    if recover and (
        (pending and pending["context"] == context and pending["revision"] >= revision)
        or (active["prediction_revision"] is not None and active["prediction_revision"] >= revision)
    ):
        return
    if not pending or pending["context"] != context:
        _pending_assets(tx, through=revision)
        pending = {"context": context, "first": time.time(), "count": 0, "tracks_all_assets": True}
    if asset_ids:
        tx.connection.execute(text("""
            INSERT INTO app_state(name,value) VALUES(:name,:revision)
            ON CONFLICT(name) DO UPDATE SET value=MAX(CAST(value AS INTEGER),:revision)
        """), [{"name": ASSET_START + aid, "revision": revision} for aid in asset_ids])
    else:
        pending["tracks_all_assets"] = False
    if pending.get("queued_revision", revision) < revision:
        pending.setdefault("next_first", time.time())
    # A long first pass must not consume its companion's entire wait
    # window. Recovery observations do not count as fresh predictions.
    if not recover and asset_ids:
        pending["last_progress"] = time.time()
    pending.update(revision=revision, count=pending["count"] + count)
    save_pending(tx, pending)


def matches_pointer(pending, pointer):
    return pending["context"] == {
        "source_set_id": pointer["source_set_id"],
        "activation_revision": pointer["activation_revision"],
    }


def ready_state(sources, tx):
    pending = read_pending(tx)
    if pending is None or not sources.tags.enabled:
        return None
    pointer = sources.tags.sources.pointer(tx)
    if not matches_pointer(pending, pointer):
        return None
    header = sources.pub.projection_header(tx, pointer["projection_id"]) if pointer["projection_id"] else None
    if header and header["prediction_revision"] >= pending["revision"]:
        return None
    if sources.jobs.active_kind(tx, "workflows.tags.source_set_build"):
        return None
    now = time.time()
    if now < pending.get("last_attempt", 0) + RETRY_SECONDS:
        return None
    if pending["count"] < RESULT_THRESHOLD and now < pending["first"] + WAIT_SECONDS:
        busy = tx.connection.execute(text("""
            SELECT EXISTS(SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING')
              AND kind IN ('workflows.library_ingest','workflows.collection_followup','workflows.tags.predict'))
        """)).scalar()
        if busy:
            return None
    # Coalesce only overlapping automatic work on the same active source
    # set. Bound deferral both after a stall and under continuous arrivals.
    if (pending.get("tracks_all_assets")
            and now < pending.get("last_progress", pending["first"]) + PAIR_WAIT_SECONDS
            and now < pending["first"] + MAX_PAIR_SECONDS):
        paired = tx.connection.exec_driver_sql("""
            SELECT 1 FROM jobs j CROSS JOIN tag_prediction_runs r USING(job_id)
            WHERE j.state IN ('QUEUED','RUNNING') AND j.kind='workflows.tags.predict'
              AND json_extract(r.manifest_json,'$.publish_after_batch')=1
              AND json_extract(r.manifest_json,'$.publication_context.source_set_id')=?
              AND json_extract(r.manifest_json,'$.publication_context.activation_revision')=?
              AND EXISTS (
                  SELECT 1 FROM json_each(r.manifest_json,'$.assets') a
                  JOIN app_state p ON p.name=?||json_extract(a.value,'$.asset_id')
              ) LIMIT 1
        """, (pointer["source_set_id"], pointer["activation_revision"], ASSET_START)).first()
        if paired:
            return None
    return pending


def _automatic_refs(owner, tx, context, candidates, publication_runs):
    """Require a receipt from the same automatic batch, profile and input."""
    if not candidates:
        return set()
    allowed = set()
    manifests = {}
    # Legacy runs predate execution recipes and have no run-prediction link.
    # Their unique fingerprint/asset artifact also needs a successful job item.
    for rid, job, profile, aid, pid in tx.connection.exec_driver_sql("""
        WITH wanted AS (SELECT value FROM json_each(?))
        SELECT r.run_id,r.job_id,r.profile_id,x.asset_id,x.prediction_id
        FROM tag_run_prediction_refs x JOIN tag_prediction_runs r USING(run_id)
        WHERE x.prediction_id IN wanted
        UNION ALL
        SELECT r.run_id,r.job_id,r.profile_id,t.asset_id,t.prediction_id
        FROM wanted w JOIN tag_prediction_artifacts t ON t.prediction_id=w.value
        JOIN tag_prediction_profiles p ON p.fingerprint=t.fingerprint
        JOIN tag_prediction_runs r ON r.profile_id=p.profile_id
        JOIN job_items i ON i.job_id=r.job_id AND i.item_key=t.asset_id
        WHERE t.execution_recipe_id IS NULL AND i.state='SUCCEEDED'
          AND json_extract(r.manifest_json,'$.publication_context') IS NOT NULL
    """, (json.dumps(sorted(candidates)),)):
        if rid not in manifests:
            record = owner.vision.run_record(tx, rid)
            manifest = json.loads(record["manifest_json"])  # run_record verifies the checksum.
            # Scoped receipts belong only to the operation that authorized this run.
            # A background refresh supplies no such grants.
            handoff = manifest.get("scope_handoff_id")
            granted = rid in publication_runs and publication_runs[rid] == handoff
            eligible = (
                manifest.get("publication_context") == context
                and manifest.get("profile_id") == profile
                and not manifest.get("manual_missing")
                and (granted or (not handoff and (
                    manifest.get("publish_after_batch") is True
                    or owner.tagging.legacy_automatic_collection(tx, job, rid, manifest)
                )))
            )
            manifests[rid] = {a["asset_id"]: a["sha256"] for a in manifest["assets"]} if eligible else {}
        if aid in manifests[rid]:
            allowed.add((profile, aid, pid, manifests[rid][aid]))
    return allowed


def authorized_sources(owner, tx, frozen, publication_runs=None):
    """The prediction revision guards freshness. Membership comes from exact receipts."""
    old = {}
    previous = frozen["expected_projection_id"]
    if previous:
        bid = tx.connection.exec_driver_sql(
            "SELECT build_id FROM tag_source_builds WHERE projection_id=? AND state!='RETIRED'",
            (previous,),
        ).scalar()
        require(bid, "STAGE_BASELINE_UNAVAILABLE")
        prior = owner.pub.frozen_input(tx, owner.pub.build(tx, bid))
        old = {s["member"]["profile_id"]: s for s in prior["sources"]}
    context = {k: frozen[k] for k in ("source_set_id", "activation_revision")}
    result = []
    for source in frozen["sources"]:
        profile = source["member"]["profile_id"]
        baseline = old.get(profile, {})
        published = {r["asset_id"]: r for r in baseline.get("outputs", ())}
        previous_states = {r["asset_id"]: r for r in baseline.get("assignments", ())}
        assignments = {r["asset_id"]: r for r in source["assignments"]}
        candidates = {
            r["prediction_id"] for r in source["outputs"]
            if published.get(r["asset_id"], {}).get("prediction_id") != r["prediction_id"]
        }
        permitted = _automatic_refs(owner, tx, context, candidates, publication_runs or {})
        outputs = []
        for row in source["outputs"]:
            aid, pid = row["asset_id"], row["prediction_id"]
            if pid not in candidates:
                outputs.append(row)
                continue
            assignment = assignments.get(aid, {})
            if (assignment.get("state") == "READY" and assignment.get("prediction_id") == pid
                    and (profile, aid, pid, row["asset_sha256"]) in permitted):
                outputs.append(row)
                continue
            # A replacement awaiting review cannot evict the previous valid result.
            assignments.pop(aid, None)
            prior_row = published.get(aid)
            if (prior_row and prior_row["asset_sha256"] == row["asset_sha256"]
                    and assignment.get("reason_code") != "COLLECTION_PREDICTIONS_CLEARED"):
                outputs.append(prior_row)
                if aid in previous_states:
                    assignments[aid] = previous_states[aid]
        result.append(source | {"outputs": outputs, "assignments": list(assignments.values())})
    return result


def reconcile_publication(sources):
    with sources.store.read() as tx:
        if ready_state(sources, tx) is None:
            return
    prepared = sources.prepare_rebuild(omit_unprocessed=True, automatic=True)
    with sources.store.write() as tx:
        pending = ready_state(sources, tx)
        if pending is None or pending["revision"] > prepared[0]["prediction_revision"]:
            return
        job = sources.accept_activation(tx, prepared, purpose=PURPOSE)
        pending.update(last_attempt=time.time(), publication_job_id=job["job_id"],
                       queued_revision=prepared[0]["prediction_revision"], queued_count=pending["count"])
        pending.pop("next_first", None)
        save_pending(tx, pending)


def acknowledge(tx, frozen):
    pending = read_pending(tx)
    if pending is None or not matches_pointer(pending, frozen):
        return
    _pending_assets(tx, through=frozen["prediction_revision"])
    if pending["revision"] <= frozen["prediction_revision"]:
        tx.connection.execute(text("DELETE FROM app_state WHERE name=:name"), {"name": KEY})
    elif pending.get("queued_revision") == frozen["prediction_revision"]:
        pending["count"] -= pending.pop("queued_count")
        pending["first"] = pending.pop("next_first", pending["first"])
        for key in ("queued_revision", "last_attempt", "publication_job_id"):
            pending.pop(key, None)
        save_pending(tx, pending)
