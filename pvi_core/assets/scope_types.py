"""Versioned scope expressions; no filesystem or model access."""

import hashlib
import re
from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from pvi_core.assets.raster import EXTENSIONS
from pvi_core.platform.config import StrictModel


def relative_path(value):
    if not isinstance(value, str) or len(value) > 32000:
        raise ValueError("invalid relative path")
    value = value.replace("\\", "/")
    if value and any(
        not part
        or part in {".", ".."}
        or part.endswith((".", " "))
        or re.search(r'[<>:"|?*\x00-\x1f]', part)
        or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part)
        for part in value.split("/")
    ):
        raise ValueError("use a canonical path under the registered root")
    return value


class Include(StrictModel):
    relative_path: str
    kind: Literal["FILE", "DIRECTORY"]
    recursive: bool = False

    _path = field_validator("relative_path")(relative_path)

    @model_validator(mode="after")
    def valid(self):
        if self.kind == "FILE" and (self.recursive or not self.relative_path):
            raise ValueError("file requires a path and recursive=false")
        return self


class Exclude(StrictModel):
    relative_path: str
    kind: Literal["FILE", "DIRECTORY"]

    _path = field_validator("relative_path")(relative_path)


class Filters(StrictModel):
    extensions: list[str] = Field(default_factory=lambda: sorted(EXTENSIONS), min_length=1)
    min_bytes: int = Field(default=0, ge=0)
    max_bytes: int | None = Field(default=None, ge=0)
    modified_from: datetime | None = None
    modified_before: datetime | None = None

    @field_validator("extensions")
    @classmethod
    def extensions_valid(cls, values):
        values = sorted(set(v.lower() for v in values))
        if not set(values) <= EXTENSIONS:
            raise ValueError("unsupported extension")
        return values

    @model_validator(mode="after")
    def valid(self):
        if self.max_bytes is not None and self.min_bytes > self.max_bytes:
            raise ValueError("invalid byte range")
        for stamp in (self.modified_from, self.modified_before):
            if stamp is not None and stamp.tzinfo is None:
                raise ValueError("timezone required")
        if self.modified_from and self.modified_before and self.modified_from >= self.modified_before:
            raise ValueError("invalid time range")
        return self


class Selection(StrictModel):
    format_version: Literal[1] = 1
    include: list[Include] = Field(min_length=1, max_length=200)
    exclude: list[Exclude] = Field(default_factory=list, max_length=200)
    filters: Filters = Field(default_factory=Filters)

    @model_validator(mode="after")
    def valid(self):
        if len(self.include) + len(self.exclude) > 200:
            raise ValueError("maximum 200 selection nodes")
        return self


def item_id(path):
    return hashlib.sha256(path.encode("utf-8")).hexdigest()
