from typing import Literal

from pydantic import Field, model_validator

from pvi_core.platform.config import StrictModel


class BatchCommand(StrictModel):
    operation: Literal["SET_FAVORITE", "REPLACE_NOTE", "CLEAR_NOTE"]
    favorite: bool | None = Field(default=None, strict=True)
    note: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def fields_match(self):
        if self.operation == "SET_FAVORITE":
            if self.favorite is None or self.note is not None:
                raise ValueError("favorite required; note forbidden")
        elif self.favorite is not None or (self.operation == "REPLACE_NOTE") != (self.note is not None):
            raise ValueError("note required only for replacement; favorite forbidden")
        return self


class BatchCreate(StrictModel):
    batch_schema_version: int = Field(default=1, ge=1, le=1, strict=True)
    selection_id: str = Field(min_length=1, max_length=128)
    snapshot_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_selection_revision: int = Field(ge=1, strict=True)
    command: BatchCommand


class BatchControl(StrictModel):
    expected_attempt_id: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=1, strict=True)
