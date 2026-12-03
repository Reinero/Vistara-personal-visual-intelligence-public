"""Order scoped desktop galleries with the catalog's image sort and grouping."""

from collections import defaultdict
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from pvi_core.kernel.navigation import MAX_CATALOG_OFFSET, clamped_page_offset, film_neighbors, film_window
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.time_bounds import utc_nanoseconds
from pvi_core.kernel.types import PVIError
from pvi_core.people.catalog import gallery_revision
from pvi_core.workflows.catalog_query import CatalogQuery
from pvi_core.workflows.catalog_query_types import CatalogRule


class GalleryScope(CatalogRule):
    area: Literal["people", "mine"]
    match_assets: list[UUID] | None = Field(default=None, max_length=512)
    mode: str = "standard"
    group: str = Field(default="", max_length=128)
    view: Literal["favorites", "rated", "history"] = "favorites"
    sort: Literal["recent", "highest", "lowest"] = "recent"
    rating: int | None = Field(default=None, ge=1, le=5)
    start: datetime | None = None
    before: datetime | None = None
    album: UUID | None = None
    offset: int = Field(default=0, ge=0, le=MAX_CATALOG_OFFSET)
    limit: int = Field(default=42, ge=1, le=200)
    anchor: UUID | None = None
    resume: UUID | None = None


def ordered_people(c, query, tx, body, rule):
    rule["filters"].pop("gallery_assets", None)
    rule["filters"]["people_originals"] = {"mode": body.mode, "group": body.group}
    offset = body.offset
    anchor = body.anchor or body.resume
    if anchor:
        try:
            window = query.execute(tx, rule, navigation={
                "action": "OPEN", "current_asset_id": str(anchor), "filmstrip": True,
            }, explanations=False)
        except PVIError as exc:
            if exc.code != "NAVIGATION_CURRENT_UNAVAILABLE":
                raise
            if body.anchor:
                return film_neighbors([str(anchor)], 0, 1, 0)
        else:
            if body.anchor:
                ids = [row["asset_id"] for row in window["items"]]
                return film_neighbors(ids, window["position"], window["total_count"], window["window_start"])
            offset = window["position"] // body.limit * body.limit

    page = query.execute(tx, rule | {"page_offset": offset}, explanations=False)
    version = checksum([
        gallery_revision(tx), page["catalog"], page["asset_user"], page["capability_revision"],
        page.get("projection_version"), page.get("tag_aliases_revision"), c.store.revision(tx, "taxonomy"),
    ])
    return {
        "items": [{"asset_id": row["asset_id"], "face_count": row["face_count"]} | display(row)
                  for row in page["items"]],
        "page_offset": page["page_offset"], "total_count": page["total_count"], "page_version": version,
    }


def history_bounds(body):
    require(body.view == "history" or body.start is None and body.before is None,
            "INVALID_DATE_RANGE", status=422)
    try:
        start = utc_nanoseconds(body.start) if body.start else None
        before = utc_nanoseconds(body.before) if body.before else None
        if start is not None and before is not None and start >= before:
            raise ValueError("empty range")
    except ValueError as exc:
        raise PVIError("INVALID_DATE_RANGE", "请选择有效的日期区间。", 422) from exc
    return start, before


def personal_rows(c, tx, body):
    history_bounds(body)
    all_rows = 2**31
    if body.album and body.view == "favorites":
        page = c.assets.personal_library(tx, body.view, body.sort, body.rating, body.start, body.before, None, 1)
        identity = str(body.album)
        album = c.manual_albums.get(tx, identity)
        items = c.manual_albums.members(tx, identity, "VISIBLE", None, all_rows)["items"]
        return items, {"summary": page["summary"], "album_name": album["name"]}
    page = c.assets.personal_library(tx, body.view, body.sort, body.rating, body.start, body.before, None, all_rows)
    return page["items"], {"summary": page["summary"]}


DISPLAY_FIELDS = ("display_name", "width", "height", "format", "group_key", "group_label")


def display(row):
    return {key: row[key] for key in DISPLAY_FIELDS if key in row}


def gallery_window(query, tx, rule, asset, scope):
    if str(asset) not in scope:
        return film_neighbors([str(asset)], 0, 1, 0)
    result = query.execute(tx, rule, navigation={
        "action": "OPEN", "current_asset_id": str(asset), "filmstrip": True,
    }, explanations=False)
    ids = [item["asset_id"] for item in result["items"]]
    return film_neighbors(ids, result["position"], result["total_count"], result["window_start"])


def ordered_history(c, query, tx, body, rule):
    start, before = history_bounds(body)
    counts, summary = c.assets.rating_history_scope(tx, body.rating, start, before)
    rule["filters"]["gallery_assets"] = list(counts)
    if body.anchor:
        # Detail navigation continues to use one position per asset.
        return gallery_window(query, tx, rule, body.anchor, counts)

    # The catalog orders the distinct assets. Each contributes a contiguous
    # span of matching events, newest first within that asset.
    ordered = query.execute(tx, rule | {"limit": len(counts)}, explanations=False)["items"] if counts else []
    total = 0
    offset = body.offset
    resume = str(body.resume) if body.resume else None
    for row in ordered:
        aid = row["asset_id"]
        if aid == resume:
            offset = total // body.limit * body.limit
        total += counts[aid]

    offset = clamped_page_offset(offset, total, body.limit)
    end = offset + body.limit
    items = []
    first = 0
    for row in ordered:
        if first >= end:
            break
        aid = row["asset_id"]
        after = first + counts[aid]
        left, right = max(offset, first), min(end, after)
        if left < right:
            fields = display(row)
            part = c.assets.rating_history_events(tx, aid, body.rating, start, before, left - first, right - left)
            items.extend(event | fields for event in part)
        first = after
    return {"items": items, "page_offset": offset, "total_count": total, "summary": summary}


def register_gallery_scope(app, c):
    query = CatalogQuery(c.store, c.assets, c.tag_projection)

    @app.post("/api/browse/gallery-scope")
    def read(body: GalleryScope):
        require(body.offset % body.limit == 0, "INVALID_PAGE_OFFSET", status=422)
        with c.store.read() as tx:
            rule = body.model_dump(
                mode="json", include=set(CatalogRule.model_fields)
            ) | {"limit": body.limit}
            if body.area == "people" and body.match_assets is not None:
                if not body.match_assets:
                    return {"assets": []}
                rule["filters"]["gallery_assets"] = list(dict.fromkeys(map(str, body.match_assets)))
                matched = query.execute(tx, rule | {"limit": len(rule["filters"]["gallery_assets"])}, explanations=False)
                return {"assets": [row["asset_id"] for row in matched["items"]]}
            if (body.area == "mine" and not body.filters.sort_keys and body.filters.group_by == "none"
                    and (body.filters.folder_scopes or body.filters.folder_scope_empty or body.filters.library_ids)):
                items, extra = personal_rows(c, tx, body)
                ids = list(dict.fromkeys(item["asset_id"] for item in items))
                rule["filters"]["gallery_assets"] = ids
                visible = {}
                if ids and not body.filters.folder_scope_empty:
                    matches = query.execute(tx, rule | {"limit": len(ids)}, explanations=False)
                    visible = {item["asset_id"]: display(item) for item in matches["items"]}
                items = [item | visible[item["asset_id"]] for item in items if item["asset_id"] in visible]
                if body.anchor:
                    order = list(dict.fromkeys(item["asset_id"] for item in items))
                    aid = str(body.anchor)
                    if aid not in visible:
                        return film_neighbors([aid], 0, 1, 0)
                    position = order.index(aid)
                    first, size = film_window(len(order), position)
                    return film_neighbors(order[first:first + size], position, len(order), first)
                offset = clamped_page_offset(body.offset, len(items), body.limit)
                return extra | {"items": items[offset:offset + body.limit], "page_offset": offset,
                                "total_count": len(items),
                                "previous_history_at": items[offset - 1].get("at") if offset else None}
            if body.area == "mine" and body.view == "history":
                return ordered_history(c, query, tx, body, rule)
            if body.area == "people":
                return ordered_people(c, query, tx, body, rule)
            items, extra = personal_rows(c, tx, body)

            records = defaultdict(list)
            for item in items:
                records[item["asset_id"]].append(item)
            rule["filters"]["gallery_assets"] = list(records)

            if body.anchor:
                return gallery_window(query, tx, rule, body.anchor, records)
            if not records:
                return extra | {"items": [], "page_offset": 0, "total_count": 0}
            offset = body.offset
            if body.resume and str(body.resume) in records:
                position = gallery_window(query, tx, rule, body.resume, records)["position"]
                offset = position // body.limit * body.limit

            page = query.execute(tx, rule | {"page_offset": offset}, explanations=False)
            return extra | {
                "items": [records[row["asset_id"]][0] | display(row) for row in page["items"]],
                "page_offset": page["page_offset"], "total_count": page["total_count"],
            }
