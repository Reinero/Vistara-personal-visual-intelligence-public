"""Low-priority thumbnail maintenance, yielding between bounded catalog slices."""

from pvi_core.platform.public import compact_ingest_thumbnails

SLICE_SIZE = 16


def run(c, job, stopping):
    identity, token = job["job_id"], job["lease_token"]
    payload = job["payload"]
    counts = dict(job["checkpoint"])
    with c.store.read() as tx:
        keys, more, excluded = c.jobs.thumbnail_compaction_page(
            tx, payload, counts.get("after", ""), SLICE_SIZE, summarize="shortlist_ready" not in counts,
        )

    def keep_going():
        if stopping.is_set():
            return False
        with c.store.read() as tx:
            return not c.jobs.guard(tx, identity, token)["cancel_requested"]

    if keys and keep_going():
        result = compact_ingest_thumbnails(
            c.store, c.settings.data_dir, job_id=payload["ingest_id"],
            item_keys=keys, keep_going=keep_going,
        )
        for field in ("converted", "source_bytes", "retained_bytes", "cleanup_pending", "external_skipped"):
            if field not in result:
                continue
            counts[field] = counts.get(field, 0) + result[field]
    with c.store.write() as tx:
        running = c.jobs.guard(tx, identity, token)
        if running["cancel_requested"]:
            c.jobs.finish(tx, identity, token, "CANCELLED")
        elif stopping.is_set():
            # Resume the same slice; any already swapped WebP remains verified and usable.
            c.jobs.yield_thumbnail_compaction(tx, identity, token)
        else:
            counts["shortlist_ready"] = True
            counts["external_skipped"] = counts.get("external_skipped", 0) + excluded
            counts.setdefault("converted", 0)
            counts["checked"] = counts.get("checked", 0) + len(keys)
            if keys:
                counts["after"] = keys[-1]
            c.jobs.checkpoint(tx, identity, token, counts)
            if not more:
                c.jobs.finish(tx, identity, token, "SUCCEEDED")
            else:
                c.jobs.yield_thumbnail_compaction(tx, identity, token)
