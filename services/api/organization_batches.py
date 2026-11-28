from typing import Literal

from fastapi import Query, Request

from pvi_core.assets.batch_types import BatchControl, BatchCreate


def register_organization_batches(app, c, mutate):
    @app.post("/api/organization-batches")
    def create(body: BatchCreate, request: Request):
        return mutate(request, lambda tx: (202, c.organization_batches.create(tx, body.model_dump())))

    @app.get("/api/organization-batches")
    def listing(cursor: str | None = None, limit: int = Query(30, ge=1, le=200)):
        with c.store.read() as tx:
            return c.organization_batches.listing(tx, cursor, limit)

    @app.get("/api/organization-batches/{identity}")
    def get(identity: str):
        with c.store.read() as tx:
            return c.organization_batches.get(tx, identity)

    @app.get("/api/organization-batches/{identity}/items")
    def items(
        identity: str,
        phase: Literal["APPLY", "UNDO"] = "APPLY",
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        with c.store.read() as tx:
            return c.organization_batches.items(tx, identity, phase, cursor, limit)

    @app.get("/api/organization-batches/{identity}/attempts")
    def attempts(identity: str):
        with c.store.read() as tx:
            return c.organization_batches.attempts(tx, identity)

    @app.post("/api/organization-batches/{identity}/{action}")
    def control(
        identity: str, action: Literal["cancel", "retry", "undo"], body: BatchControl, request: Request
    ):
        return mutate(
            request, lambda tx: (200, c.organization_batches.control(tx, identity, action, body.model_dump()))
        )
