"""Durable publication intent for automatic collection tagging."""

import json
import time

from sqlalchemy import text

KEY = "automatic-tag-publication"
ASSET_START = KEY + ":"
ASSET_END = KEY + ";"
PURPOSE = "collection_tag_publication"
WAIT_SECONDS = 30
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
    return pending


def reconcile_publication(sources):
    with sources.store.read() as tx:
        if ready_state(sources, tx) is None:
            return
    prepared = sources.prepare_rebuild(omit_unprocessed=True)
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
