import re
from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from pvi_core.assets.raster import RasterFormat
from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.time_bounds import utc_nanoseconds
from pvi_core.platform.config import StrictModel


class CatalogClause(StrictModel):
    field: Literal["folder", "name", "date", "score", "favorite", "orientation", "digikam", "digikam_rating"]
    value: str = Field(min_length=1, max_length=128)
    exclude: bool = Field(default=False, strict=True)
    start: datetime | None = None
    before: datetime | None = None

    @model_validator(mode="after")
    def validate_operand(self):
        if self.field == "date":
            if (
                self.start is None
                or self.before is None
                or utc_nanoseconds(self.start) >= utc_nanoseconds(self.before)
            ):
                raise ValueError("invalid date interval")
        elif self.start is not None or self.before is not None:
            raise ValueError("interval is only valid for dates")
        if self.field == "folder":
            self.value = relative_path(self.value)
            if not self.value:
                raise ValueError("folder required")
        if self.field in {"score", "digikam_rating"} and not re.fullmatch(r"(?:[<>]=?|=)?[1-5]", self.value):
            raise ValueError("invalid personal score")
        if self.field == "favorite" and self.value not in {"yes", "no"}:
            raise ValueError("favorite requires yes or no")
        if self.field == "orientation" and self.value not in {"landscape", "square", "portrait"}:
            raise ValueError("invalid image orientation")
        return self


BrowseOrder = Literal[
    "name_asc",
    "name_desc",
    "imported_asc",
    "imported_desc",
    "modified_asc",
    "modified_desc",
    "bytes_asc",
    "bytes_desc",
    "area_asc",
    "area_desc",
    "path_asc",
    "path_desc",
    "created_asc",
    "created_desc",
    "format_asc",
    "format_desc",
    "rating_asc",
    "rating_desc",
    "orientation_asc",
    "orientation_desc",
]
BrowseSortKey = BrowseOrder | Literal["tags_asc", "tags_desc", "people_asc", "people_desc"]
GalleryGroup = Literal["none", "path", "format", "people", "week", "month", "year"]


def uses_people_order(filters):
    return filters.get("group_by") == "people" or any(
        key.startswith("people_") for key in filters.get("sort_keys") or ()
    )


class BrowseFolder(StrictModel):
    library: str = Field(min_length=1, max_length=128)
    directory: str = Field(default="", max_length=1024)
    exclude: bool = Field(default=False, strict=True)

    _directory = field_validator("directory")(relative_path)


class PeopleOriginals(StrictModel):
    mode: str = Field(default="standard", max_length=64)
    group: str = Field(default="", max_length=128)


class BrowseFilters(StrictModel):
    people_originals: PeopleOriginals | None = None
    people_group: str | None = Field(default=None, max_length=100)
    people_version: str | None = Field(default=None, max_length=64)
    library_ids: list[str] = Field(default_factory=list, max_length=50)
    directory: str | None = None
    folder_scopes: list[BrowseFolder] = Field(default_factory=list, max_length=50)
    folder_scope_empty: bool = Field(default=False, strict=True)
    recursive: bool = True
    path_text: str = Field(default="", max_length=500)
    formats: list[RasterFormat] = Field(default_factory=list)
    min_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)
    max_bytes: int | None = Field(default=None, ge=0, le=2**63 - 1)
    min_width: int | None = Field(default=None, ge=0, le=2**63 - 1)
    max_width: int | None = Field(default=None, ge=0, le=2**63 - 1)
    min_height: int | None = Field(default=None, ge=0, le=2**63 - 1)
    max_height: int | None = Field(default=None, ge=0, le=2**63 - 1)
    modified_from: datetime | None = None
    modified_before: datetime | None = None
    imported_from: datetime | None = None
    imported_before: datetime | None = None
    imported_unknown: bool = Field(default=False, strict=True)
    favorite: bool | None = Field(default=None, strict=True)
    catalog_clauses: list[CatalogClause] = Field(default_factory=list, max_length=12)
    sort: BrowseOrder = "imported_desc"
    sort_keys: list[BrowseSortKey] = Field(default_factory=list, max_length=3)
    group_by: GalleryGroup = "none"
    gallery_assets: list[str] | None = None

    @field_validator("directory")
    @classmethod
    def path(cls, value):
        return relative_path(value) if value is not None else None

    @model_validator(mode="after")
    def bounds(self):
        if len({key.rsplit("_", 1)[0] for key in self.sort_keys}) != len(self.sort_keys):
            raise ValueError("排序条件不能重复")
        for kind in ("bytes", "width", "height"):
            lo, hi = getattr(self, "min_" + kind), getattr(self, "max_" + kind)
            if lo is not None and hi is not None and lo > hi:
                raise ValueError("invalid range")
        for t in (self.modified_from, self.modified_before):
            if t is not None:
                utc_nanoseconds(t)
        if self.modified_from and self.modified_before and self.modified_from >= self.modified_before:
            raise ValueError("invalid date range")
        for value in (self.imported_from, self.imported_before):
            if value is not None:
                utc_nanoseconds(value)
        if self.imported_from and self.imported_before and self.imported_from >= self.imported_before:
            raise ValueError("invalid import date range")
        if self.imported_unknown and (self.imported_from or self.imported_before):
            raise ValueError("unknown import date cannot have a range")
        return self


class BrowseQuery(BrowseFilters):
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=200)
