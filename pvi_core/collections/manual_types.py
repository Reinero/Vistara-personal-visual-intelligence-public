from typing import Literal

from pydantic import Field, field_validator, model_validator

from pvi_core.platform.config import StrictModel


class ManualAlbumCreate(StrictModel):
    manual_album_schema_version: int = Field(default=1, ge=1, le=1, strict=True)
    name: str

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        value = value.strip()
        if not 1 <= len(value) <= 100:
            raise ValueError("name must contain 1..100 code points")
        return value


class ManualAlbumRevision(StrictModel):
    expected_revision: int = Field(ge=1, strict=True)


class ManualAlbumRename(ManualAlbumRevision):
    name: str
    valid_name = field_validator("name")(ManualAlbumCreate.valid_name.__func__)


class ManualMove(ManualAlbumRevision):
    asset_id: str = Field(min_length=1, max_length=128)
    before_asset_id: str | None = Field(default=None, min_length=1, max_length=128)


class ManualMemberSelection(ManualAlbumRevision):
    selection_schema_version: int = Field(default=2, ge=2, le=2, strict=True)
    scope: Literal["EXPLICIT_IDS", "CURRENT_PAGE", "ALL_MEMBERS"]
    visibility: Literal["VISIBLE", "ALL_IDENTITIES"] = "ALL_IDENTITIES"
    asset_ids: list[str] = Field(default_factory=list, max_length=10000)
    page_cursor: str | None = Field(default=None, max_length=256)
    expected_store_id: str = Field(min_length=1, max_length=128)
    expected_catalog_revision: int = Field(ge=0, strict=True)
    page_limit: int = Field(default=50, ge=1, le=200, strict=True)

    @model_validator(mode="after")
    def valid_scope(self):
        if any(not isinstance(i, str) or not 0 < len(i) <= 128 for i in self.asset_ids) or len(
            set(self.asset_ids)
        ) != len(self.asset_ids):
            raise ValueError("unique valid asset IDs required")
        if self.scope == "ALL_MEMBERS" and (self.asset_ids or self.visibility != "ALL_IDENTITIES"):
            raise ValueError("all members use all identities and no client list")
        if self.scope != "ALL_MEMBERS" and not self.asset_ids:
            raise ValueError("selected IDs required")
        if self.scope != "CURRENT_PAGE" and self.page_cursor is not None:
            raise ValueError("cursor only belongs to current page")
        return self


class ManualMemberBatchCreate(StrictModel):
    member_batch_schema_version: int = Field(default=1, ge=1, le=1, strict=True)
    album_id: str = Field(min_length=1, max_length=128)
    expected_album_revision: int = Field(ge=1, strict=True)
    selection_id: str = Field(min_length=1, max_length=128)
    snapshot_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_selection_revision: int = Field(ge=1, strict=True)
    operation: Literal["ADD", "REMOVE"]


class ManualMemberBatchControl(StrictModel):
    expected_revision: int = Field(ge=1, strict=True)
    expected_attempt_id: str = Field(min_length=1, max_length=128)
    expected_album_revision: int = Field(ge=1, strict=True)
