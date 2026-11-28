"""Explicit D2 maintenance APIs; no new v3 query or correction semantics."""

from typing import Literal

from fastapi import Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, model_validator

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from services.api.tagging import Scope, page


class Member(StrictModel):
    source_id: str
    profile_id: str


class Definition(StrictModel):
    format_version: int = Field(ge=1, le=1, strict=True)
    aggregation_version: int = Field(ge=1, le=1, strict=True)
    members: list[Member] = Field(min_length=1, max_length=8)
    conflict_groups: list[list[str]] = Field(max_length=128)


class Selection(StrictModel):
    asset_ids: list[str] | None = Field(default=None, min_length=1, max_length=100000)
    library_scope: Scope | None = None
    include_hidden: bool = False

    @model_validator(mode="after")
    def scope(self):
        if (self.asset_ids is None) == (self.library_scope is None):
            raise ValueError("Choose one scope")
        return self


class Activate(StrictModel):
    selection_id: str
    expected_activation_revision: int = Field(ge=0, strict=True)
    expected_projection_id: str | None
    confirm_partial: bool = Field(default=False, strict=True)


class Deactivate(StrictModel):
    selection_id: str
    expected_activation_revision: int = Field(ge=0, strict=True)
    expected_projection_id: str | None
    confirm: bool = Field(strict=True)

    @model_validator(mode="after")
    def confirmed(self):
        if not self.confirm:
            raise ValueError("Explicit confirmation required")
        return self


class State(StrictModel):
    state: Literal["AVAILABLE", "REVOKED", "ARCHIVED"]
    expected_revision: int = Field(ge=1, strict=True)


class Group(StrictModel):
    selection_id: str


class Empty(StrictModel):
    pass


class GC(StrictModel):
    apply: bool = False


def register_source_sets(app, c, mutate):
    w = c.source_sets

    def write(request, fn, status=200):
        return mutate(request, lambda tx: (status, fn(tx)), authorize=lambda tx: c.tags.available())

    def activate_checked(request, sid, body, deactivate=False):
        key = request.headers.get("idempotency-key", "")
        require(0 < len(key) <= 128, "IDEMPOTENCY_KEY_REQUIRED", status=422)

        def replay():
            return c.store.replay(
                request.method,
                request.url.path,
                key,
                request.state.payload,
                authorize=lambda tx: c.tags.available(),
            )

        if receipt := replay():
            return JSONResponse(receipt[1], status_code=receipt[0])
        try:
            prepared = w.prepare_activation(sid, body.model_dump(), deactivate)
        except PVIError:
            # Another request may have committed this key during preparation.
            if receipt := replay():
                return JSONResponse(receipt[1], status_code=receipt[0])
            raise
        return write(request, lambda tx: w.accept_activation(tx, prepared), 202)

    @app.post("/api/tags/source-sets")
    def create(body: Definition, request: Request):
        def action(tx):
            result = w.create(tx, body.model_dump())
            return (201 if result["created"] else 200, result)

        return mutate(request, action, authorize=lambda tx: c.tags.available())

    @app.get("/api/tags/source-sets")
    def sets(cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        c.tags.available()
        with c.store.read() as tx:
            rows = [
                {
                    "source_set_id": r["source_set_id"],
                    "definition": c.tags.sources.definition(tx, r["source_set_id"]),
                    "created_at": r["created_at"],
                }
                for r in c.tags.sources.definition_records(tx)
            ]
            return page(sorted(rows, key=lambda r: r["source_set_id"]), cursor, limit)

    @app.get("/api/tags/source-sets/{sid}")
    def get_set(sid: str):
        c.tags.available()
        with c.store.read() as tx:
            return {"source_set_id": sid, "definition": c.tags.sources.definition(tx, sid)}

    @app.post("/api/tags/source-sets/deactivate-preview")
    def deactivate_preview(body: Empty):
        return w.preview(None, {}, True)

    @app.post("/api/tags/source-sets/deactivate")
    def deactivate(body: Deactivate, request: Request):
        return activate_checked(request, None, body, True)

    @app.post("/api/tags/source-sets/{sid}/preview")
    def preview(sid: str, body: Selection):
        return w.preview(sid, body.model_dump(exclude_none=True))

    @app.post("/api/tags/source-sets/{sid}/activate")
    def activate(sid: str, body: Activate, request: Request):
        return activate_checked(request, sid, body)

    @app.get("/api/tags/source-set-builds/{bid}")
    def build(bid: str):
        c.tags.available()
        with c.store.read() as tx:
            return w.summary(tx, bid)

    @app.post("/api/tags/model-sources/{sid}/state")
    def state(sid: str, body: State, request: Request):
        return write(request, lambda tx: w.change_state(tx, sid, body.model_dump()))

    @app.post("/api/tags/source-sets/{sid}/prediction-runs")
    def predict(sid: str, body: Group, request: Request):
        return write(
            request,
            lambda tx: {k: v for k, v in w.create_group(tx, sid, body.model_dump()).items() if k != "input"},
            202,
        )

    @app.get("/api/tags/source-set-prediction-runs/{gid}")
    def group(gid: str):
        c.tags.available()
        with c.store.read() as tx:
            result = w.group(tx, gid)
            return {k: v for k, v in result.items() if k != "input"}

    @app.post("/api/tags/source-set-prediction-runs/{gid}/cancel")
    def cancel(gid: str, body: Empty, request: Request):
        return write(request, lambda tx: {k: v for k, v in w.cancel_group(tx, gid).items() if k != "input"})

    @app.post("/api/tags/source-set-prediction-runs/{gid}/retry")
    def retry(gid: str, body: Empty, request: Request):
        return write(
            request, lambda tx: {k: v for k, v in w.retry_group(tx, gid).items() if k != "input"}, 202
        )

    @app.post("/api/tags/source-set-chunks/gc")
    def gc(body: GC, request: Request):
        return write(request, lambda tx: w.gc_chunks(tx, body.apply))
