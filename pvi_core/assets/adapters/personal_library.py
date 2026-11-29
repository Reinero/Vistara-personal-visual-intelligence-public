"""Read views of the existing asset organization events."""

from sqlalchemy import text

from pvi_core.assets.adapters.browse import offset_for
from pvi_core.kernel.navigation import clamped_page_offset, film_neighbors, film_window
from pvi_core.kernel.organization import iter_history
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.time_bounds import iso_utc_nanoseconds, utc_nanoseconds


def personal_library(store, organization, tx, view, sort, rating, start, before, cursor, limit, page_offset=None, anchor=None):
    organization.validate_watermark(tx)
    signature = checksum(
        [
            view,
            sort,
            rating,
            start.isoformat() if start else None,
            before.isoformat() if before else None,
            store.local_user(tx),
            store.revision(tx),
            store.revision(tx, "asset_user"),
        ]
    )
    offset = offset_for(cursor, signature)
    # Deterministically resolve one available file per visible asset. The event
    # stream remains complete for each selected asset, including old v1 events.
    rows = tx.connection.execute(
        text("""
        WITH files AS (
          SELECT f.asset_id, replace(f.normalized_path,char(92),'/') AS path,
            row_number() OVER(PARTITION BY f.asset_id ORDER BY f.normalized_path,f.file_id) AS choice
          FROM asset_files f JOIN libraries l USING(library_id) JOIN asset_visibility v USING(asset_id)
          WHERE l.enabled=1 AND v.hidden=0 AND f.status='AVAILABLE'
        )
        SELECT e.*, f.path FROM asset_organization_events e JOIN files f USING(asset_id)
        WHERE f.choice=1 ORDER BY e.asset_id,e.revision
    """)
    ).mappings()
    start_ns = utc_nanoseconds(start) if start else None
    before_ns = utc_nanoseconds(before) if before else None
    selected = []
    summary = {"favorites": 0, "rated": 0, "history": 0, "stars": [0] * 5}
    current = None

    def finish_asset(item):
        summary["favorites"] += int(item["favorite"])
        if item["rating"] is not None:
            summary["rated"] += 1
            summary["stars"][item["rating"] - 1] += 1
        if view != "history":
            selected.append(item)

    for row, event in iter_history(rows):
        aid = event["asset_id"]
        if current is None or current["asset_id"] != aid:
            if current is not None:
                finish_asset(current)
            current = {
                "asset_id": aid,
                "display_name": row["path"].rsplit("/", 1)[-1],
                "favorite": False,
                "favorite_at": None,
                "rating": None,
                "rated_at": None,
            }
        when = iso_utc_nanoseconds(event["created_at"])
        date = event["created_at"] if when is not None else None
        favorite = event["favorite"]
        if current["favorite"] != favorite:
            current.update(favorite=favorite, favorite_at=date if favorite else None)
        old_rating, new_rating = current["rating"], event.get("rating")
        if old_rating != new_rating:
            current.update(rating=new_rating, rated_at=date if new_rating is not None else None)
            summary["history"] += 1
            if view == "history":
                if (
                    (start_ns is None or when is not None and when >= start_ns)
                    and (before_ns is None or when is not None and when < before_ns)
                    and (rating is None or rating in (old_rating, new_rating))
                ):
                    selected.append(
                        {
                            "asset_id": aid,
                            "display_name": current["display_name"],
                            "at": date,
                            "revision": event["revision"],
                            "event_id": event["event_id"],
                            "previous_rating": old_rating,
                            "rating": new_rating,
                        }
                    )
    if current is not None:
        finish_asset(current)

    def newest(item, key):
        when = iso_utc_nanoseconds(item[key])
        return -when if when is not None else float("inf")

    if view == "favorites":
        selected = [item for item in selected if item["favorite"]]
        selected.sort(key=lambda item: (newest(item, "favorite_at"), item["asset_id"]))
    elif view == "rated":
        selected = [
            item for item in selected if item["rating"] is not None and rating in (None, item["rating"])
        ]
        multiplier = {"recent": 0, "highest": -1, "lowest": 1}[sort]
        selected.sort(
            key=lambda item: (multiplier * item["rating"], newest(item, "rated_at"), item["asset_id"])
        )
    else:
        selected.sort(key=lambda item: (newest(item, "at"), item["asset_id"], -item["revision"]))
    if anchor is not None:
        ids = list(dict.fromkeys(item["asset_id"] for item in selected))
        if anchor not in ids:
            return film_neighbors([anchor], 0, 1, 0)
        position = ids.index(anchor)
        first, count = film_window(len(ids), position)
        return film_neighbors(ids[first:first + count], position, len(ids), first)
    if page_offset is not None:
        offset = clamped_page_offset(page_offset, len(selected), limit)
    require(offset <= len(selected), "CURSOR_STALE")
    return {
        "items": selected[offset : offset + limit],
        **({"page_offset": offset} if page_offset is not None else {}),
        "total_count": len(selected),
        "summary": summary,
        **({"previous_history_at": selected[offset - 1]["at"]} if view == "history" and offset else {}),
        "snapshot": signature,
        "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(selected) else None,
    }
