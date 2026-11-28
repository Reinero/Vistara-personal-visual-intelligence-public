from fastapi import Query, Request
from pydantic import Field

from pvi_core.assets.selection_types import SelectionInput
from pvi_core.platform.config import StrictModel


class SelectionRevision(StrictModel):
    expected_revision: int = Field(ge=1, strict=True)


def register_fixed_selections(app, c, mutate):
    @app.post("/api/asset-selections")
    def prepare(body: SelectionInput, request: Request):
        return mutate(request, lambda tx: (202, c.selections.prepare(tx, body.model_dump(mode="json"))))

    @app.get("/api/asset-selections")
    def history(cursor: str | None = None, limit: int = Query(30, ge=1, le=200)):
        with c.store.read() as tx:
            return c.selections.listing(tx, cursor, limit)

    @app.get("/api/asset-selections/{identity}")
    def selection(identity: str):
        with c.store.read() as tx:
            return c.selections.get(tx, identity)

    @app.get("/api/asset-selections/{identity}/items")
    def items(identity: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return c.selections.items(tx, identity, cursor, limit)

    @app.post("/api/asset-selections/{identity}/cancel")
    def cancel(identity: str, body: SelectionRevision, request: Request):
        return mutate(request, lambda tx: (200, c.selections.cancel(tx, identity, body.expected_revision)))
