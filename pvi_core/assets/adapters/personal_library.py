"""Read views of the existing asset organization events."""

import json
from itertools import groupby

from sqlalchemy import text

from pvi_core.assets.adapters.browse import offset_for
from pvi_core.assets.adapters.digikam_ratings import SOURCE_SCORES
from pvi_core.kernel.navigation import clamped_page_offset, film_neighbors, film_window
from pvi_core.kernel.organization import iter_history
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.time_bounds import iso_utc_nanoseconds, utc_nanoseconds

# An event is a rating change when it differs from its verified predecessor.
# The page query mirrors the transitions and filter used during validation.
RATING_CHANGES = """
    changes AS (
      SELECT e.asset_id,e.event_id,e.revision,
         json_extract(p.data_json,'$.rating') AS previous_rating,
         json_extract(e.data_json,'$.rating') AS rating,
         json_extract(e.data_json,'$.created_at') AS at,
         pvi_iso_ns(json_extract(e.data_json,'$.created_at')) AS at_ns
      FROM asset_organization_events e
      LEFT JOIN asset_organization_events p ON p.event_id=e.previous_event_id
      WHERE {scope} AND json_extract(e.data_json,'$.rating') IS NOT json_extract(p.data_json,'$.rating')
    )
"""
HISTORY_MATCH = """
    (:start_ns IS NULL OR at_ns>=:start_ns)
    AND (:before_ns IS NULL OR at_ns<:before_ns)
    AND (:rating IS NULL OR :rating=previous_rating OR :rating=rating)
"""


def rating_history_scope(organization, tx, rating, start_ns, before_ns):
    """Accumulate weights during integrity validation without rereading the ledger."""
    visible = set(tx.connection.execute(text("""
        SELECT v.asset_id FROM asset_visibility v
        WHERE v.hidden=0 AND EXISTS (
            SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
            WHERE f.asset_id=v.asset_id AND f.status='AVAILABLE' AND l.enabled=1
        ) AND EXISTS (
            SELECT 1 FROM asset_organization_events e WHERE e.asset_id=v.asset_id
        )
    """)).scalars())
    matching = []
    summary = {"favorites": 0, "rated": 0, "history": 0, "stars": [0] * 5}
    for aid, events in groupby(organization.validated_events(tx), key=lambda event: event["asset_id"]):
        if aid not in visible:
            # groupby consumes the remaining events through the validator.
            continue
        old_rating = None
        matched, newest = 0, None
        for event in events:
            new_rating = event.get("rating")
            if old_rating == new_rating:
                continue
            summary["history"] += 1
            if rating is None or rating in (old_rating, new_rating):
                when = iso_utc_nanoseconds(event["created_at"])
                if (start_ns is None or when is not None and when >= start_ns) and (
                    before_ns is None or when is not None and when < before_ns
                ):
                    matched += 1
                    if when is not None and (newest is None or when > newest):
                        newest = when
            old_rating = new_rating
        summary["favorites"] += event["favorite"]
        if old_rating is not None:
            summary["rated"] += 1
            summary["stars"][old_rating - 1] += 1
        if matched:
            matching.append((-newest if newest is not None else float("inf"), aid, matched))
    matching.sort()
    return {aid: count for _, aid, count in matching}, summary


def rating_history_events(tx, asset_id, rating, start_ns, before_ns, offset, limit):
    changes = RATING_CHANGES.format(scope="e.asset_id=:asset_id")
    rows = tx.connection.execute(text(f"""
        WITH {changes}
        SELECT asset_id,event_id,revision,rating,previous_rating,
               CASE WHEN at_ns IS NOT NULL THEN at END AS at
        FROM changes WHERE {HISTORY_MATCH}
        ORDER BY at_ns DESC NULLS LAST,revision DESC LIMIT :limit OFFSET :offset
        """), {"asset_id": asset_id, "rating": rating, "start_ns": start_ns,
               "before_ns": before_ns, "offset": offset, "limit": limit}).mappings()
    return [dict(row) for row in rows]


def chronological_history(organization, tx, rating, start_ns, before_ns, offset, limit,
                          page_offset, anchor, signature):
    counts, summary = rating_history_scope(organization, tx, rating, start_ns, before_ns)
    if anchor is not None:
        if anchor not in counts:
            return film_neighbors([anchor], 0, 1, 0)
        ids = list(counts)
        position = ids.index(anchor)
        first, size = film_window(len(ids), position)
        return film_neighbors(ids[first:first + size], position, len(ids), first)

    total = sum(counts.values())
    if page_offset is not None:
        offset = clamped_page_offset(page_offset, total, limit)
    require(offset <= total, "CURSOR_STALE")
    previous = int(offset > 0)
    changes = RATING_CHANGES.format(scope="e.asset_id IN (SELECT value FROM json_each(:matched_assets))")
    rows = tx.connection.execute(text(f"""
        WITH {changes}, page AS MATERIALIZED (
          SELECT asset_id,event_id,revision,rating,previous_rating,at_ns,
                 CASE WHEN at_ns IS NOT NULL THEN at END AS at
          FROM changes WHERE {HISTORY_MATCH}
          ORDER BY at_ns DESC NULLS LAST,asset_id,revision DESC LIMIT :limit OFFSET :offset
        )
        SELECT asset_id,event_id,revision,rating,previous_rating,at, (
            SELECT f.normalized_path FROM asset_files f JOIN libraries l USING(library_id)
            WHERE f.asset_id=page.asset_id AND f.status='AVAILABLE' AND l.enabled=1
            ORDER BY f.normalized_path,f.file_id LIMIT 1
        ) AS path
        FROM page ORDER BY at_ns DESC NULLS LAST,asset_id,revision DESC
        """), {"rating": rating, "start_ns": start_ns, "before_ns": before_ns,
                "limit": limit + previous, "offset": offset - previous, "matched_assets": json.dumps(list(counts))}).mappings() if total else ()
    items = []
    for row in rows:
        item = dict(row)
        item["display_name"] = item.pop("path").replace(chr(92), "/").rsplit("/", 1)[-1]
        items.append(item)
    return {
        "items": items[previous:],
        **({"page_offset": offset} if page_offset is not None else {}),
        "total_count": total,
        "summary": summary,
        **({"previous_history_at": items[0]["at"]} if previous else {}),
        "snapshot": signature,
        "next_cursor": f"{signature}:{offset + limit}" if offset + limit < total else None,
    }


def personal_library(store, organization, tx, view, sort, rating, start, before, cursor, limit, page_offset=None, anchor=None):
    if view != "history":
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
    if view == "history":
        start_ns = utc_nanoseconds(start) if start else None
        before_ns = utc_nanoseconds(before) if before else None
        return chronological_history(organization, tx, rating, start_ns, before_ns, offset, limit,
                                     page_offset, anchor, signature)
    # Deterministically resolve one available file per visible asset. The event
    # stream remains complete for each selected asset, including old v1 events.
    rows = tx.connection.execute(
        text("""
        WITH files AS MATERIALIZED (
          SELECT ids.asset_id, (
              SELECT replace(f.normalized_path,char(92),'/')
              FROM asset_files f JOIN libraries l USING(library_id)
              WHERE f.asset_id=ids.asset_id AND f.status='AVAILABLE' AND l.enabled=1
              ORDER BY f.normalized_path,f.file_id LIMIT 1
          ) AS path
          FROM (SELECT DISTINCT asset_id FROM asset_organization_events) ids
          JOIN asset_visibility v USING(asset_id) WHERE v.hidden=0
        )
        SELECT e.*, f.path FROM asset_organization_events e JOIN files f USING(asset_id)
        WHERE f.path IS NOT NULL ORDER BY e.asset_id,e.revision
    """)
    ).mappings()
    selected = []
    summary = {"favorites": 0, "rated": 0, "history": 0, "stars": [0] * 5}
    current = None
    inherited = {row.asset_id: (row.rating, row.path.rsplit("/", 1)[-1])
                 for row in tx.connection.execute(text(f"""
        SELECT m.asset_id,min(r.rating) AS rating,min(replace(source_file.normalized_path,char(92),'/')) AS path
        {SOURCE_SCORES} AND EXISTS (SELECT 1 FROM asset_visibility v WHERE v.asset_id=m.asset_id AND v.hidden=0)
        GROUP BY m.asset_id HAVING min(r.rating)=max(r.rating)
    """))}
    manual_rating = False

    def finish_asset(item):
        imported = inherited.pop(item["asset_id"], None)
        if imported and not manual_rating:
            item["rating"] = imported[0]
        summary["favorites"] += int(item["favorite"])
        if item["rating"] is not None:
            summary["rated"] += 1
            summary["stars"][item["rating"] - 1] += 1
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
        manual_rating = "rating" in event
        if old_rating != new_rating:
            current.update(rating=new_rating, rated_at=date if new_rating is not None else None)
            summary["history"] += 1
    if current is not None:
        finish_asset(current)
    for aid, (score, name) in inherited.items():
        summary["rated"] += 1
        summary["stars"][score - 1] += 1
        if view == "rated":
            selected.append({"asset_id": aid, "display_name": name, "favorite": False, "favorite_at": None,
                             "rating": score, "rated_at": None})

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
        "snapshot": signature,
        "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(selected) else None,
    }
