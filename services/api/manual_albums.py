import json
from typing import Literal

from fastapi import Query, Request

from pvi_core.assets.selection_types import MemberSelectionInput
from pvi_core.collections.manual_types import (
    ManualAlbumCreate,
    ManualAlbumRename,
    ManualAlbumRevision,
    ManualMemberBatchControl,
    ManualMemberBatchCreate,
    ManualMemberSelection,
    ManualMove,
)
from pvi_core.kernel.navigation import MAX_CATALOG_OFFSET
from pvi_core.kernel.tag_types import checksum, require


def register_manual_albums(app, c, mutate):
    def reconcile():
        c.manual_member_batches.reconcile()
        c.selections.reconcile_members()

    def write(request, action, status=200):
        reconcile()

        def perform(tx):
            value = action(tx)
            receipt = value.get(
                "operation_receipt", {"changed": True, "event_id": None, "original_expected_revision": None}
            )
            receipt["request_hash"] = checksum(json.loads(request._body))
            return status, value | {"operation_receipt": receipt}

        return mutate(request, perform)

    @app.post("/api/manual-albums")
    def create(body: ManualAlbumCreate, request: Request):
        return write(request, lambda tx: c.manual_albums.create(tx, body.model_dump()), 201)

    @app.get("/api/manual-albums")
    def listing(
        state: Literal["ACTIVE", "ARCHIVED", "ALL"] = "ACTIVE",
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        reconcile()
        with c.store.read() as tx:
            return c.manual_albums.listing(tx, state, cursor, limit)

    @app.get("/api/manual-albums/{identity}")
    def get(identity: str):
        reconcile()
        with c.store.read() as tx:
            return c.manual_albums.get(tx, identity)

    @app.post("/api/manual-albums/{identity}/rename")
    def rename(identity: str, body: ManualAlbumRename, request: Request):
        return write(request, lambda tx: c.manual_albums.control(tx, identity, "rename", body.model_dump()))

    @app.post("/api/manual-albums/{identity}/move-member")
    def move(identity: str, body: ManualMove, request: Request):
        return write(
            request, lambda tx: c.manual_albums.control(tx, identity, "move-member", body.model_dump())
        )

    @app.post("/api/manual-albums/{identity}/archive")
    def archive(identity: str, body: ManualAlbumRevision, request: Request):
        return write(request, lambda tx: c.manual_albums.control(tx, identity, "archive", body.model_dump()))

    @app.post("/api/manual-albums/{identity}/restore")
    def restore(identity: str, body: ManualAlbumRevision, request: Request):
        return write(request, lambda tx: c.manual_albums.control(tx, identity, "restore", body.model_dump()))

    @app.get("/api/manual-albums/{identity}/members")
    def members(
        identity: str,
        visibility: Literal["VISIBLE", "ALL_IDENTITIES"] = "VISIBLE",
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        page_offset: int | None = Query(None, ge=0, le=MAX_CATALOG_OFFSET),
    ):
        require(page_offset is None or cursor is None and page_offset % limit == 0, "INVALID_PAGE_OFFSET", status=422)
        reconcile()
        with c.store.read() as tx:
            return c.manual_albums.members(tx, identity, visibility, cursor, limit, page_offset=page_offset)

    @app.post("/api/manual-albums/{identity}/member-selection")
    def selection(identity: str, body: ManualMemberSelection, request: Request):
        def action(tx):
            data = body.model_dump()
            data["album_id"] = identity
            data["expected_album_revision"] = data.pop("expected_revision")
            data = MemberSelectionInput.model_validate(data).model_dump()
            return c.selections.prepare_member(tx, data)

        return write(request, action, 202)

    @app.post("/api/manual-albums/{identity}/member-selections/{selection_id}/cancel")
    def cancel_selection(identity: str, selection_id: str, body: ManualAlbumRevision, request: Request):
        def action(tx):
            old = c.selections.get(tx, selection_id)
            require(
                old["selection_schema_version"] == 2 and old["album_id"] == identity,
                "SELECTION_PURPOSE_MISMATCH",
                status=422,
            )
            value = c.selections.cancel(tx, selection_id, body.expected_revision)
            return value | {
                "operation_receipt": {
                    "changed": value["revision"] != old["revision"],
                    "event_id": None,
                    "original_expected_revision": body.expected_revision,
                }
            }

        return write(request, action)

    @app.post("/api/manual-member-batches")
    def batch_create(body: ManualMemberBatchCreate, request: Request):
        return write(request, lambda tx: c.manual_member_batches.create(tx, body.model_dump()), 202)

    @app.get("/api/manual-member-batches")
    def batch_listing(cursor: str | None = None, limit: int = Query(30, ge=1, le=200)):
        reconcile()
        with c.store.read() as tx:
            return c.manual_member_batches.listing(tx, cursor, limit)

    @app.get("/api/manual-member-batches/{identity}")
    def batch_get(identity: str):
        reconcile()
        with c.store.read() as tx:
            return c.manual_member_batches.get(tx, identity)

    @app.get("/api/manual-member-batches/{identity}/items")
    def batch_items(identity: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        reconcile()
        with c.store.read() as tx:
            return c.manual_member_batches.items(tx, identity, cursor, limit)

    @app.get("/api/manual-member-batches/{identity}/attempts")
    def batch_attempts(identity: str):
        reconcile()
        with c.store.read() as tx:
            return c.manual_member_batches.attempts(tx, identity)

    @app.post("/api/manual-member-batches/{identity}/{action}")
    def batch_control(
        identity: str, action: Literal["cancel", "retry"], body: ManualMemberBatchControl, request: Request
    ):
        return write(
            request, lambda tx: c.manual_member_batches.control(tx, identity, action, body.model_dump())
        )
