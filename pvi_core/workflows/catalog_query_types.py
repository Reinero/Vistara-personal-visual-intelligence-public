"""Read-only composition transport shared by query and ephemeral navigation."""

from typing import Literal

from pydantic import Field, model_validator

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.kernel.navigation import MAX_CATALOG_OFFSET
from pvi_core.platform.config import StrictModel


class CatalogRule(StrictModel):
    filters: BrowseFilters = Field(default_factory=BrowseFilters)
    filter_query: str | None = Field(default=None, max_length=4096)
    query_schema_version: int = Field(default=3, ge=1, le=3, strict=True)
    label_scope: Literal["CONFIRMED", "EFFECTIVE", "PREDICTED"] = "EFFECTIVE"
    prediction_scope: dict | None = None
    tag_status: Literal["ready", "not_ready", "has_tags", "no_tags"] | None = None
    label_presence: Literal["has_tags", "no_tags"] | None = None
    order_by_tags: bool = Field(default=False, strict=True)


class CatalogRequest(CatalogRule):
    cursor: str | None = Field(default=None, max_length=256)
    limit: int = Field(default=50, ge=1, le=200)
    page_offset: int | None = Field(default=None, ge=0, le=MAX_CATALOG_OFFSET, strict=True)

    @model_validator(mode="after")
    def validate_position(self):
        if self.page_offset is not None and (self.cursor is not None or self.page_offset % self.limit):
            raise ValueError("page_offset must be page-aligned and exclusive with cursor")
        return self
