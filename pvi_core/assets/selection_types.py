from typing import Literal

from pydantic import Field, model_validator

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.platform.config import StrictModel


class SelectionInput(StrictModel):
    selection_schema_version: int = Field(default=1, ge=1, le=1, strict=True)
    scope: Literal["EXPLICIT_IDS", "CURRENT_PAGE", "ALL_MATCHING"]
    query: BrowseFilters
    asset_ids: list[str] = Field(default_factory=list, max_length=10000)
    page_cursor: str | None = Field(default=None, max_length=256)
    page_limit: int = Field(default=30, ge=1, le=200, strict=True)
    expected_store_id: str = Field(min_length=1, max_length=128)
    expected_catalog_revision: int = Field(ge=0, strict=True)
    expected_asset_user_revision: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def scope_matches(self):
        if any(not isinstance(v, str) or not v or len(v) > 128 for v in self.asset_ids):
            raise ValueError("invalid asset identity")
        if len(set(self.asset_ids)) != len(self.asset_ids):
            raise ValueError("duplicate asset identities")
        if (self.scope == "ALL_MATCHING") != (not self.asset_ids):
            raise ValueError("all matching has no explicit IDs; other modes require IDs")
        if self.scope != "CURRENT_PAGE" and self.page_cursor is not None:
            raise ValueError("only CURRENT_PAGE accepts a cursor")
        if self.scope == "CURRENT_PAGE" and len(self.asset_ids) > self.page_limit:
            raise ValueError("page identity count exceeds page size")
        if self.query.directory is not None and len(self.query.library_ids) != 1:
            raise ValueError("directory requires exactly one library")
        return self


class MemberSelectionInput(StrictModel):
    selection_schema_version: int = Field(default=2, ge=2, le=2, strict=True)
    purpose: Literal["MEMBER_REMOVE"] = "MEMBER_REMOVE"
    album_id: str = Field(min_length=1, max_length=128)
    expected_album_revision: int = Field(ge=1, strict=True)
    scope: Literal["EXPLICIT_IDS", "CURRENT_PAGE", "ALL_MEMBERS"]
    visibility: Literal["VISIBLE", "ALL_IDENTITIES"] = "ALL_IDENTITIES"
    asset_ids: list[str] = Field(default_factory=list, max_length=10000)
    page_cursor: str | None = Field(default=None, max_length=256)
    page_limit: int = Field(default=50, ge=1, le=200, strict=True)
    expected_store_id: str = Field(min_length=1, max_length=128)
    expected_catalog_revision: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def members_match(self):
        if any(not v or len(v) > 128 for v in self.asset_ids) or len(set(self.asset_ids)) != len(
            self.asset_ids
        ):
            raise ValueError("invalid member identities")
        if (self.scope == "ALL_MEMBERS") != (not self.asset_ids):
            raise ValueError("all members has no IDs; other scopes need IDs")
        if self.scope == "ALL_MEMBERS" and self.visibility != "ALL_IDENTITIES":
            raise ValueError("all members includes identities")
        if self.scope != "CURRENT_PAGE" and self.page_cursor is not None:
            raise ValueError("cursor only for current page")
        if self.scope == "CURRENT_PAGE" and len(self.asset_ids) > self.page_limit:
            raise ValueError("page exceeds limit")
        return self
