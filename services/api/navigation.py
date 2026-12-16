"""B3a transport. All query/media ownership lives behind workflow ports."""

from time import perf_counter
from typing import Annotated, Literal

from fastapi import Query, Request
from fastapi.responses import Response
from pydantic import Field, StrictBool, StrictInt, ValidationError, field_validator, model_validator

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.catalog_query_types import CatalogRule
from pvi_core.workflows.navigation import BrowseNavigation


class NavigationFilters(BrowseFilters):
    recursive: StrictBool = True

    @field_validator(
        "min_bytes", "max_bytes", "min_width", "max_width", "min_height", "max_height", mode="before"
    )
    @classmethod
    def strict_number(cls, value):
        if value is not None and type(value) is not int:
            raise ValueError("strict integer required")
        return value


class CatalogOrigin(StrictModel):
    kind: Literal["CATALOG"]
    filters: NavigationFilters


class QueryOrigin(CatalogRule):
    kind: Literal["QUERY"]
    filters: NavigationFilters
    expected_projection_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_source_set_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_tag_aliases_revision: StrictInt | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def pin_requires_query(self):
        if (
            self.expected_projection_id
            or self.expected_source_set_id
            or self.expected_tag_aliases_revision is not None
        ) and not ((self.filter_query or "").strip() or self.tag_status or self.order_by_tags):
            raise ValueError("an expected publication requires a tag query")
        return self


class ManualOrigin(StrictModel):
    kind: Literal["MANUAL_ALBUM"]
    album_id: str = Field(min_length=1, max_length=128)
    expected_album_revision: StrictInt = Field(ge=1)
    visibility: Literal["VISIBLE"]


class SmartOrigin(StrictModel):
    kind: Literal["SMART_ALBUM"]
    album_id: str = Field(min_length=1, max_length=128)
    expected_album_revision: StrictInt = Field(ge=1)


class NavigationRequest(StrictModel):
    version: StrictInt = Field(ge=1, le=1)
    action: Literal["OPEN", "REFRESH", "PREVIOUS", "NEXT", "FIRST", "LAST"]
    origin: Annotated[CatalogOrigin | QueryOrigin | ManualOrigin | SmartOrigin, Field(discriminator="kind")]
    current_asset_id: str = Field(min_length=1, max_length=128)
    context: str | None = Field(default=None, max_length=16384)

    @model_validator(mode="after")
    def context_required(self):
        if (self.action in {"OPEN", "REFRESH"}) != (self.context is None):
            raise ValueError("context must accompany navigation, never opening")
        return self


class RenditionQuery(StrictModel):
    usage: Literal["GRID", "VIEWER"] = "GRID"
    origin: Annotated[CatalogOrigin | QueryOrigin | ManualOrigin | SmartOrigin, Field(discriminator="kind")]
    asset_ids: list[str] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def viewer_single(self):
        if self.usage == "VIEWER" and len(self.asset_ids) != 1:
            raise ValueError("viewer qualification requires one asset")
        return self

    @field_validator("asset_ids")
    @classmethod
    def unique_ids(cls, values):
        if any(not value or len(value) > 128 for value in values) or len(set(values)) != len(values):
            raise ValueError("invalid asset identities")
        return values


class RenditionPrepare(StrictModel):
    ticket: str = Field(min_length=1, max_length=16384)
    recipe_id: Literal["fit1600", "fit2560"]


class RenditionBackfill(StrictModel):
    selection_id: str = Field(min_length=1, max_length=128)
    expected_revision: StrictInt = Field(ge=1)
    snapshot_checksum: str = Field(pattern="^[0-9a-f]{64}$")
    recipe_id: Literal["fit1600", "fit2560"]


def register_navigation(app, c, mutate):
    navigation = BrowseNavigation(c.store, c.assets, c.manual_albums, c.albums, c.settings.images.max_pixels)
    app.state.browse_navigation = navigation

    @app.post("/api/browse/renditions/backfill")
    def backfill(body: RenditionBackfill, request: Request):
        return mutate(
            request,
            lambda tx: c.renditions.prepare_backfill(
                tx, body.selection_id, body.expected_revision, body.snapshot_checksum, body.recipe_id
            ),
        )

    @app.post("/api/browse/renditions/query")
    def renditions(body: RenditionQuery):
        return navigation.qualify(body.origin.model_dump(mode="json"), body.asset_ids, body.usage == "VIEWER")

    @app.post("/api/browse/renditions")
    def prepare(body: RenditionPrepare, request: Request):
        def action(tx):
            item, sha = navigation.preparation_input(tx, body.ticket, body.recipe_id)
            return c.renditions.prepare(tx, item, sha, body.recipe_id)

        return mutate(request, action)

    @app.post("/api/browse/navigation/adjacent")
    def adjacent(body: NavigationRequest, include_span: bool = False):
        if body.action != "OPEN" or body.origin.kind not in {"CATALOG", "QUERY"}:
            raise PVIError("NAVIGATION_CONTEXT_INVALID", "无效的相邻图片查询", 422)
        return navigation.adjacent(body.model_dump(mode="json"), include_span=include_span)

    @app.post("/api/browse/navigation/detail")
    def detail(body: NavigationRequest, original: bool = False, asset_only: bool = False):
        if body.action != "OPEN" or body.origin.kind != "CATALOG":
            raise PVIError("NAVIGATION_CONTEXT_INVALID", "无效的详情预览查询", 422)
        return navigation.navigate(body.model_dump(mode="json"), detail=True, original=original, asset_only=asset_only)

    @app.post("/api/browse/navigation")
    def browse(request: Request):
        try:
            body = NavigationRequest.model_validate(request.state.payload)
        except ValidationError as exc:
            raise PVIError("NAVIGATION_INPUT_INVALID", "导航输入无效", 422) from exc
        return navigation.navigate(body.model_dump(mode="json"))

    @app.get("/api/browse/media")
    @app.head("/api/browse/media", include_in_schema=False)
    def media(
        ticket: str = Query(max_length=16384),
        priority: Literal["legacy", "foreground", "prefetch", "adjacent"] = "legacy",
        variant: Literal["preview", "fit1600", "fit2560", "original", "detail", "psd-composite"] = "preview",
    ):
        started = perf_counter()
        result = navigation.media(ticket, variant, priority=priority)
        if result is None:
            return Response(status_code=202, headers={"Cache-Control": "no-store"})
        raw, mime, metadata = result
        return Response(
            raw,
            media_type=mime,
            headers={
                "Cache-Control": "no-store",
                "X-PVI-Media": metadata,
                "Server-Timing": f"preview;dur={(perf_counter()-started)*1000:.2f}",
            },
        )
