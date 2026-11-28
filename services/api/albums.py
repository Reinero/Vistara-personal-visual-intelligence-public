from typing import Literal

from fastapi import Query, Request
from pydantic import Field, model_validator

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from services.api.tagging import Scope


class Definition(StrictModel):
    version: int = Field(default=1, strict=True)
    name: str = Field(min_length=1, max_length=100)
    query_schema_version: int = Field(default=2, strict=True)
    label_scope: Literal["EFFECTIVE", "CONFIRMED", "PREDICTED"] = "EFFECTIVE"
    prediction_scope: dict | None = None
    filter_expression: dict
    library_scope: Scope
    include_hidden: bool = False
    sort: str = "imported_desc"
    browse_filters: BrowseFilters | None = None

    def durable(self):
        data = self.model_dump(mode="json")
        if self.version != 3:
            require(self.browse_filters is None, "ALBUM_DEFINITION_UNSUPPORTED", status=422)
            data.pop("browse_filters")
        if self.version == 1:
            require(self.prediction_scope is None, "ALBUM_DEFINITION_UNSUPPORTED", status=422)
            data.pop("prediction_scope")
        return data


class Preview(StrictModel):
    definition: Definition


class Create(Preview):
    preview_token: str
    name: str | None = Field(default=None, min_length=1, max_length=100)


class Revision(StrictModel):
    expected_revision: int = Field(ge=1)


class Update(Revision):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    definition: Definition | None = None
    preview_token: str | None = None

    @model_validator(mode="after")
    def change(self):
        if self.name is None and self.definition is None:
            raise ValueError("Specify name or definition")
        return self


def register_albums(app, c, mutate):
    owner, workflow = c.collections, c.albums

    def write(req, action, status=200):
        return mutate(req, lambda tx: (status, action(tx)), authorize=lambda tx: owner.available())

    @app.post("/api/albums/preview")
    def preview(body: Preview):
        return workflow.preview(body.definition.durable())

    @app.post("/api/albums")
    def create(body: Create, request: Request):
        return write(
            request,
            lambda tx: workflow.save(tx, body.definition.durable(), body.preview_token, name=body.name),
            201,
        )

    @app.get("/api/albums")
    def listing(
        state: Literal["ACTIVE", "ARCHIVED", "ALL"] = "ACTIVE",
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        with c.store.read() as tx:
            return owner.list(tx, state, cursor, limit)

    @app.get("/api/albums/{identity}")
    def get(identity: str):
        with c.store.read() as tx:
            row = owner.get(tx, identity)
            reason = "ALBUM_ARCHIVED" if row["state"] == "ARCHIVED" else None
            if reason is None and row["definition"].get("version") == 1:
                try:
                    reason = c.tag_governance.projection_status(tx)["reason_code"]
                except PVIError as exc:
                    reason = exc.code
            if reason is None:
                try:
                    workflow.validate_saved(tx, row)
                except PVIError as e:
                    reason = e.code
            suggestion = None
            if reason == "SOURCE_SET_UPGRADE_REQUIRED":
                try:
                    suggestion = c.source_sets.pub.legacy_scope_suggestion(tx)
                except PVIError as exc:
                    suggestion = {"source_id": None, "prediction_scope": None, "reason_code": exc.code}
            return row | {
                "scope_upgrade_suggestion": suggestion,
                "execution_available": reason is None,
                "reason_code": reason,
                "compatibility_state": "NEEDS_SCOPE_UPGRADE"
                if reason == "SOURCE_SET_UPGRADE_REQUIRED"
                else "UNCHANGED",
            }

    @app.post("/api/albums/{identity}/update")
    def update(identity: str, body: Update, request: Request):
        def action(tx):
            if body.definition is not None:
                require(body.preview_token, "ALBUM_PREVIEW_STALE")
                return workflow.save(
                    tx,
                    body.definition.durable(),
                    body.preview_token,
                    identity,
                    body.expected_revision,
                    body.name,
                )
            return owner.save(tx, identity=identity, expected=body.expected_revision, name=body.name)

        return write(request, action)

    @app.post("/api/albums/{identity}/archive")
    def archive(identity: str, body: Revision, request: Request):
        return write(
            request,
            lambda tx: owner.save(tx, identity=identity, expected=body.expected_revision, state="ARCHIVED"),
        )

    @app.post("/api/albums/{identity}/restore")
    def restore(identity: str, body: Revision, request: Request):
        return write(
            request,
            lambda tx: owner.save(tx, identity=identity, expected=body.expected_revision, state="ACTIVE"),
        )

    @app.get("/api/albums/{identity}/items")
    def items(identity: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return workflow.items(identity, cursor, limit)
