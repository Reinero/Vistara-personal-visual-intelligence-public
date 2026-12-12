from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import Query, Request, Response
from pydantic import Field, model_validator
from sqlalchemy import text

from pvi_core.assets.query_types import BrowseQuery
from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.navigation import MAX_CATALOG_OFFSET
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.time_bounds import utc_nanoseconds
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.taxonomy.multi_source_query import prepare
from pvi_core.workflows.browse_tag_index import browse_tag_index
from pvi_core.workflows.catalog_query import CatalogQuery
from pvi_core.workflows.catalog_query_types import CatalogRequest
from services.api.home_read_view import HomeReadViews, HomeViewChanged


class OrganizationWrite(StrictModel):
    expected_revision: int = Field(ge=0, strict=True)
    favorite: bool = Field(strict=True)
    note: str = Field(max_length=4000)


class OrganizationUndo(StrictModel):
    expected_revision: int = Field(ge=1, strict=True)
    event_id: str = Field(min_length=1)


class FeedbackWrite(StrictModel):
    expected_revision: int = Field(ge=0, strict=True)
    rating: int | None = Field(default=None, ge=1, le=5, strict=True)
    favorite: bool | None = Field(default=None, strict=True)
    inherit_rating: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_change(self):
        if not self.model_fields_set & {"rating", "favorite"} and not self.inherit_rating:
            raise ValueError("rating or favorite is required")
        if self.inherit_rating and "rating" in self.model_fields_set:
            raise ValueError("restore and set rating cannot be combined")
        if "favorite" in self.model_fields_set and self.favorite is None:
            raise ValueError("favorite must be a boolean")
        return self


def feedback_state(tx, event):
    from pvi_core.assets.adapters.digikam_ratings import rating_state

    base = {key: event.get(key) for key in ("asset_id", "revision", "rating", "favorite")}
    imported = rating_state(tx, event)
    return base | imported if imported["digikam_ratings"] else base


def gallery_thumbnail_bytes(assets, asset_id):
    raw = assets.thumbnail(asset_id, browsable=True)
    webp = raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"
    return raw, "image/webp" if webp else "image/png"


def register_local_browse(app, c, mutate):
    from services.api.gallery_scope import register_gallery_scope

    register_gallery_scope(app, c)
    from services.api.folder_rename import recover_interrupted_folder_rename
    from services.api.gallery_files import register_gallery_files

    from services.api.gallery_transfer import register_gallery_transfer

    register_gallery_files(app, c, mutate)
    register_gallery_transfer(app, c)
    recover_interrupted_folder_rename(c)
    combined = CatalogQuery(c.store, c.assets, c.tag_projection)
    home = HomeReadViews(c.store)

    @app.post("/api/browse/query")
    def query(body: CatalogRequest):
        with c.store.read() as tx:
            result = combined.execute(tx, body.model_dump(mode="json"))
        if result["canonical_text"]:
            c.evaluation_workflows.record_development_searches([body.filter_query, result["canonical_text"]])
        with c.store.read() as tx:
            combined.verify_result(tx, result)
        return result

    @app.post("/api/browse/home")
    def home_query(
        body: CatalogRequest,
        view: str | None = Query(None, max_length=160),
        bootstrap: bool = False,
        explanations: bool = True,
        resume: UUID | None = None,
    ):
        require(not body.cursor and not body.filters.people_group, "HOME_VIEW_QUERY_INVALID", status=422)
        libraries = body.filters.library_ids
        library = str(libraries[0]) if len(libraries) == 1 else None

        def read_page():
            with home.open(view, bootstrap=bootstrap and not body.page_offset, library=library) as (tx, snapshot):
                query = body.model_dump(mode="json")
                result = combined.execute(tx, query, explanations=explanations)
                if resume:
                    asset_id = str(resume)
                    found = any(item["asset_id"] == asset_id for item in result["items"])
                    if not found:
                        try:
                            anchor = combined.execute(
                                tx, query, explanations=False,
                                navigation={"current_asset_id": asset_id, "action": "OPEN", "filmstrip": True},
                            )
                        except PVIError as exc:
                            if exc.code != "NAVIGATION_CURRENT_UNAVAILABLE":
                                raise
                        else:
                            position = anchor["position"]
                            offset = min(MAX_CATALOG_OFFSET, position // body.limit * body.limit)
                            result = combined.execute(tx, query | {"page_offset": offset}, explanations=explanations)
                            found = any(item["asset_id"] == asset_id for item in result["items"])
                    result["resume_found"] = found
            return result, snapshot

        try:
            result, snapshot = read_page()
        except HomeViewChanged as exc:
            if view or body.page_offset or resume or not exc.retry_first_page:
                raise
            result, snapshot = read_page()
        if result["canonical_text"]:
            c.evaluation_workflows.record_development_searches([body.filter_query, result["canonical_text"]])
        return dict(result, home_view=snapshot)

    @app.get("/api/browse/path-suggestions")
    def path_suggestions(field: Literal["name", "folder"], q: str = Query(min_length=1, max_length=128)):
        name = "substr(rel,length(rtrim(rel,replace(rel,'/','')))+1)"
        value = name if field == "name" else f"rtrim(substr(rel,1,length(rel)-length({name})), '/')"
        with c.store.read() as tx:
            rows = tx.connection.execute(text(f"""
                WITH paths AS (
                    SELECT replace(substr(f.normalized_path,length(rtrim(l.root,'/\\'))+2),'\\','/') AS rel
                    FROM asset_files f JOIN libraries l USING(library_id) JOIN assets a USING(asset_id)
                    LEFT JOIN asset_visibility v USING(asset_id)
                    WHERE l.enabled=1 AND l.retired_at IS NULL AND f.status='AVAILABLE'
                      AND a.retired_at IS NULL AND COALESCE(v.hidden,0)=0
                )
                SELECT DISTINCT {value} AS suggestion FROM paths
                WHERE instr(pvi_casefold({value}),pvi_casefold(:q))>0 AND length({value})<=128
                ORDER BY suggestion LIMIT 8
            """), {"q": q})
            return {"items": list(rows.scalars())}

    @app.get("/api/browse/fullscreen-revision")
    def fullscreen_revision():
        from pvi_core.kernel.tag_types import checksum

        with c.store.read() as tx:
            _, guards = home.regular._watermarks(tx)
            guards["album_events"] = tx.connection.execute(
                text("SELECT max(rowid) FROM manual_album_events")
            ).scalar_one()
            return {"revision": checksum(guards)}

    @app.get("/api/browse/home-view")
    def home_view(view: str = Query(..., max_length=160)):
        with home.open(view) as (_, snapshot):
            return snapshot

    @app.get("/api/browse/assets/{asset_id}/thumbnail")
    def gallery_thumbnail(asset_id: str):
        raw, media_type = gallery_thumbnail_bytes(c.assets, asset_id)
        return Response(raw, media_type=media_type)

    @app.get("/api/browse/assets/{asset_id}/published-tags")
    def published_tags(asset_id: str, projection_id: str, source_id: str | None = None):
        with c.store.read() as tx:
            asset = c.assets.detail(tx, asset_id)
            require(not asset["hidden"], "NOT_FOUND", status=404)
            pointer = c.tags.sources.pointer(tx)
            require(pointer["projection_id"] == projection_id, "QUERY_CONTEXT_CHANGED")
            prediction = {
                "selection": "FIXED_SOURCES" if source_id else "ALL_ACTIVE",
                "source_ids": [source_id] if source_id else [],
                "support": "ANY",
            }

            _, ids, _ = c.tag_projection.resolve_scope(tx, 3, "EFFECTIVE", prediction, True)
            projection = c.tag_governance.projection(tx, paged=True)
            data = projection["data"]
            if load := projection.get("load_assets"):
                data = load([asset_id])

            def one_asset(view):
                return {
                    **view,
                    "assets": {asset_id: view["assets"][asset_id]} if asset_id in view["assets"] else {},
                }

            require(projection.get("format_version") == 3, "SOURCE_SET_UPGRADE_REQUIRED")
            view = prepare(
                {
                    **data,
                    "confirmed_view": one_asset(data["confirmed_view"]),
                    "source_views": {sid: one_asset(item) for sid, item in data["source_views"].items()},
                },
                ids,
                prediction,
            )
            concepts = {item["concept_id"]: item for item in data["concepts"]}
            return {
                "asset_id": asset_id,
                "projection_version": projection_id,
                "source_set_id": pointer["source_set_id"],
                "sources": [
                    {
                        "source_id": sid,
                        "coverage": "READY" if row.get("ready") else row.get("coverage_state", "UNPROCESSED"),
                        "tags": [
                            {
                                "raw_tag": item["raw_tag"],
                                "concept": concepts.get(item["concept_id"]),
                                "category": item["category"],
                                "score": item.get("score"),
                            }
                            for item in row.get("predicted", [])
                        ],
                    }
                    for sid, entry in view["source_views"].items()
                    for row in [entry["assets"].get(asset_id, {})]
                ],
            }

    @app.get("/api/browse/tag-index")
    def tag_index(
        projection_id: str,
        source: str = "any",
        asset_id: str | None = None,
        q: str = Query("", max_length=128),
        cursor: str | None = Query(None, max_length=100),
        limit: int = Query(40, ge=1, le=100),
        category: Literal["artist", "character", "copyright", "general", "meta", "rating"] | None = None,
        home_view: str | None = Query(None, max_length=160),
        first_paint: bool = False,
    ):
        if home_view:
            require(not asset_id, "HOME_VIEW_QUERY_INVALID", status=422)
            with home.open(home_view) as (tx, snapshot):
                return dict(browse_tag_index(c, tx, projection_id, source, asset_id, q, cursor, limit, category),
                            home_view=snapshot)
        with c.store.read() as tx:
            return browse_tag_index(c, tx, projection_id, source, asset_id, q, cursor, limit, category, first_paint=first_paint)

    @app.post("/api/browse/assets")
    def browse(body: BrowseQuery):
        with c.store.read() as tx:
            return c.assets.browse(tx, body.model_dump())

    @app.get("/api/browse/directories")
    def directories(
        library_id: str,
        directory: str = "",
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        q: str = Query("", max_length=128),
    ):
        from pvi_core.kernel.types import PVIError

        try:
            directory = relative_path(directory)
        except ValueError as exc:
            raise PVIError("INVALID_DIRECTORY", "请选择图库内目录", 422) from exc
        with c.store.read() as tx:
            return c.assets.directories(tx, library_id, directory, cursor, limit, q)

    @app.get("/api/browse/personal")
    def personal(
        view: Literal["favorites", "rated", "history"] = "favorites",
        sort: Literal["recent", "highest", "lowest"] = "recent",
        rating: int | None = Query(None, ge=1, le=5),
        start: datetime | None = None,
        before: datetime | None = None,
        cursor: str | None = Query(None, max_length=128),
        limit: int = Query(42, ge=1, le=200),
        page_offset: int | None = Query(None, ge=0, le=MAX_CATALOG_OFFSET),
        anchor: str | None = Query(None, max_length=128),
    ):
        from pvi_core.kernel.types import PVIError

        try:
            first = utc_nanoseconds(start) if start else None
            last = utc_nanoseconds(before) if before else None
            if first is not None and last is not None and first >= last:
                raise ValueError("empty range")
        except ValueError as exc:
            raise PVIError("INVALID_DATE_RANGE", "请选择有效的日期区间。", 422) from exc
        require(view == "history" or start is None and before is None, "INVALID_DATE_RANGE", status=422)
        with c.store.read() as tx:
            require(page_offset is None or cursor is None and page_offset % limit == 0,
                    "INVALID_PAGE_OFFSET", status=422)
            return c.assets.personal_library(tx, view, sort, rating, start, before, cursor, limit, page_offset, anchor)

    @app.get("/api/assets/{asset_id}/organization")
    def organization(asset_id: str):
        with c.store.read() as tx:
            return c.assets.organization(tx, asset_id)

    @app.get("/api/assets/{asset_id}/feedback")
    def feedback(asset_id: str):
        with c.store.read() as tx:
            return feedback_state(tx, c.assets.organization(tx, asset_id))

    @app.post("/api/assets/{asset_id}/feedback")
    def write_feedback(asset_id: str, body: FeedbackWrite, request: Request):
        fields = body.model_dump(exclude_unset=True, exclude={"expected_revision"})
        return mutate(
            request,
            lambda tx: (
                200,
                feedback_state(tx, c.assets.organize(tx, asset_id, expected=body.expected_revision, **fields)),
            ),
        )

    @app.post("/api/assets/{asset_id}/organization")
    def save(asset_id: str, body: OrganizationWrite, request: Request):
        return mutate(
            request,
            lambda tx: (
                200,
                c.assets.organize(
                    tx, asset_id, expected=body.expected_revision, favorite=body.favorite, note=body.note
                ),
            ),
        )

    @app.post("/api/assets/{asset_id}/organization/undo")
    def undo(asset_id: str, body: OrganizationUndo, request: Request):
        return mutate(
            request,
            lambda tx: (
                200,
                c.assets.organize(tx, asset_id, expected=body.expected_revision, undo_event=body.event_id),
            ),
        )

    return home
