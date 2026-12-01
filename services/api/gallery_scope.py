"""Order scoped desktop galleries with the catalog's image sort and grouping."""

from collections import Counter, defaultdict
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import text

from pvi_core.workflows.catalog_query_types import CatalogRule
from pvi_core.kernel.navigation import clamped_page_offset, film_neighbors, film_window
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.time_bounds import utc_nanoseconds
from pvi_core.kernel.types import PVIError
from pvi_core.people.catalog import Catalog, VISIBLE
from pvi_core.workflows.catalog_query import CatalogQuery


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
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=42, ge=1, le=200)
    anchor: UUID | None = None
    resume: UUID | None = None


def people_rows(tx, mode, group):
    if not group:
        rows = tx.connection.execute(text(f"""
            SELECT asset_id,count(*) AS faces
            FROM people_faces WHERE asset_id IN ({VISIBLE})
            GROUP BY asset_id ORDER BY min(position)
        """)).all()
        return [{"asset_id": asset, "face_count": count} for asset, count in rows]
    catalog = Catalog(tx, membership_only=True)
    saved = catalog.state["groups"].get(group)
    if saved is None:
        saved = next((row for row in catalog.groups(mode, portraits=False)[0] if row["key"] == group), None)
    faces = saved["items"] if saved else []
    counts = Counter(catalog.assets[face] for face in faces if face in catalog.assets)
    return [{"asset_id": asset, "face_count": count} for asset, count in counts.items()]


def personal_rows(c, tx, body):
    require(body.view == "history" or body.start is None and body.before is None,
            "INVALID_DATE_RANGE", status=422)
    try:
        start = utc_nanoseconds(body.start) if body.start else None
        before = utc_nanoseconds(body.before) if body.before else None
        if start is not None and before is not None and start >= before:
            raise ValueError("empty range")
    except ValueError as exc:
        raise PVIError("INVALID_DATE_RANGE", "请选择有效的日期区间。", 422) from exc
    all_rows = 2**31
    if body.album and body.view == "favorites":
        page = c.assets.personal_library(tx, body.view, body.sort, body.rating, body.start, body.before, None, 1)
        identity = str(body.album)
        album = c.manual_albums.get(tx, identity)
        items = c.manual_albums.members(tx, identity, "VISIBLE", None, all_rows)["items"]
        return items, {"summary": page["summary"], "album_name": album["name"]}
    page = c.assets.personal_library(tx, body.view, body.sort, body.rating, body.start, body.before, None, all_rows)
    return page["items"], {"summary": page["summary"]}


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
            extra = {}
            if body.area == "people":
                items = people_rows(tx, body.mode, body.group)
            else:
                items, extra = personal_rows(c, tx, body)

            records = defaultdict(list)
            for item in items:
                records[item["asset_id"]].append(item)
            rule["filters"]["gallery_assets"] = list(records)

            def window(asset):
                if str(asset) not in records:
                    return film_neighbors([str(asset)], 0, 1, 0)
                result = query.execute(tx, rule, navigation={
                    "action": "OPEN", "current_asset_id": str(asset), "filmstrip": True,
                }, explanations=False)
                ids = [item["asset_id"] for item in result["items"]]
                return film_neighbors(ids, result["position"], result["total_count"], result["window_start"])

            if body.anchor:
                return window(body.anchor)
            if not records:
                return extra | {"items": [], "page_offset": 0, "total_count": 0}
            offset = body.offset
            if body.resume and str(body.resume) in records:
                offset = window(body.resume)["position"] // body.limit * body.limit

            def decorate(row, item):
                return item | {key: row[key] for key in (
                    "display_name", "width", "height", "format", "group_key", "group_label",
                ) if key in row}

            if body.area == "mine" and body.view == "history":
                # Ranking is per image; preserve every rating event in its existing order.
                ordered = []
                cursor = None
                while True:
                    page = query.execute(tx, rule | {"limit": 10000, "cursor": cursor})
                    for row in page["items"]:
                        ordered.extend(decorate(row, item) for item in records[row["asset_id"]])
                    cursor = page["next_cursor"]
                    if not cursor:
                        break
                offset = clamped_page_offset(offset, len(ordered), body.limit)
                return extra | {"items": ordered[offset:offset + body.limit], "page_offset": offset,
                                "total_count": len(ordered)}

            page = query.execute(tx, rule | {"page_offset": offset}, explanations=False)
            return extra | {
                "items": [decorate(row, records[row["asset_id"]][0]) for row in page["items"]],
                "page_offset": page["page_offset"], "total_count": page["total_count"],
            }
