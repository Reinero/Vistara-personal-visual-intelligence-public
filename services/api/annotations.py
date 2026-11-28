from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field, StrictInt, model_validator

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel


class AnnotationBody(StrictModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Source(AnnotationBody):
    library_ids: list[str] | None = None
    count: int = Field(default=200, ge=1, le=500)
    accept_small_pool: bool = False
    template_id: str | None = None
    template_version: str | None = None

    @model_validator(mode="after")
    def choice(self):
        if bool(self.library_ids) == bool(self.template_id) or bool(self.template_id) != bool(
            self.template_version
        ):
            raise ValueError("Choose libraries or one registered template")
        return self


class Create(AnnotationBody):
    name: str = Field(min_length=1, max_length=100)
    source: Source
    purpose: Literal["DEVELOPMENT", "TEST"] = "DEVELOPMENT"


class Revision(AnnotationBody):
    expected_revision: int = Field(ge=1)


class Activate(Revision):
    pool_hash: str
    query_set_hash: str
    protocol_version: str


class Clone(Revision):
    name: str = Field(min_length=1, max_length=100)


class QueryData(AnnotationBody):
    text: str = Field(min_length=1, max_length=500)
    language: Literal["zh", "en"] = "zh"
    category: Literal["COLOR", "SCENE", "COMPOSITION", "CHARACTER", "OTHER"] = "OTHER"
    intent_id: str = Field(min_length=1, max_length=100)


class QueryRevise(QueryData):
    expected_query_revision: int = Field(ge=1)


class QueryReview(AnnotationBody):
    expected_query_revision: int = Field(ge=1)
    decision: Literal["ACCEPT", "REJECT"]
    note: str = Field(default="", max_length=2000)


class ItemRevision(AnnotationBody):
    expected_item_revision: int = Field(ge=0)
    view_session_id: str | None = Field(default=None, max_length=100)
    client_event_id: str | None = Field(default=None, max_length=128)


class Judgment(ItemRevision):
    decision: Literal["GRADE", "SKIP"]
    grade: StrictInt | None = Field(default=None, ge=0, le=2)
    skip_reason: Literal["UNCERTAIN", "IMAGE_UNAVAILABLE", "QUERY_PROBLEM", "OTHER"] | None = None
    preview_kind: Literal["ORIGINAL", "THUMBNAIL", "NONE"]

    @model_validator(mode="after")
    def valid(self):
        if self.decision == "GRADE" and (
            self.grade is None or self.skip_reason is not None or self.preview_kind == "NONE"
        ):
            raise ValueError("GRADE needs a grade and available preview")
        if self.decision == "SKIP" and (self.grade is not None or self.skip_reason is None):
            raise ValueError("SKIP needs a reason, never a grade")
        return self


class Position(AnnotationBody):
    view_session_id: str = Field(min_length=1, max_length=100)
    item_id: str
    expected_position_revision: int = Field(ge=0)


class Skip(AnnotationBody):
    item_id: str
    expected_item_revision: int = Field(ge=0)


class Issue(AnnotationBody):
    issue_id: UUID
    type: Literal["QUERY_AMBIGUOUS", "QUERY_NOT_USEFUL", "TRANSLATION_MISMATCH", "IMAGE_PROBLEM", "OTHER"]
    description: str = Field(min_length=1, max_length=2000)
    query_version: str | None = None
    asset_id: str | None = None
    skip: Skip | None = None


class IssueReview(AnnotationBody):
    expected_issue_revision: int = Field(ge=1)
    action: Literal["RESOLVE", "DISMISS", "REOPEN"]
    resolution: str = Field(min_length=1, max_length=2000)
    query_resolution: Literal["CONFIRM_ORIGINAL", "REQUIRES_NEW_VERSION"] | None = None


class Comment(AnnotationBody):
    expected_issue_revision: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=2000)


def register_annotations(app, c, mutate):
    a = c.annotations
    router = APIRouter(prefix="/api/evaluation")
    P = "/annotation-projects"

    def write(
        request, body, fn, status=200, preflight=None, preflight_key="_verified_preview", authorize=None
    ):
        a.available()
        data = body.model_dump(mode="json")
        if data.get("client_event_id") and data["client_event_id"] != request.headers.get("idempotency-key"):
            raise PVIError("IDEMPOTENCY_CONFLICT", "client_event_id 必须与幂等键一致", 409)
        if preflight:
            receipt = c.store.replay(
                request.method,
                request.url.path,
                request.headers.get("idempotency-key", ""),
                request.state.payload,
                authorize=authorize,
            )
            if receipt:
                return JSONResponse(receipt[1], status_code=receipt[0])
            try:
                data[preflight_key] = preflight(data)
            except Exception:
                # A concurrent same-key request may have committed after the first
                # read. Its receipt wins over a now-stale preview/revision error.
                receipt = c.store.replay(
                    request.method,
                    request.url.path,
                    request.headers.get("idempotency-key", ""),
                    request.state.payload,
                    authorize=authorize,
                )
                if receipt:
                    return JSONResponse(receipt[1], status_code=receipt[0])
                raise
        return mutate(request, lambda tx: (status, fn(tx, data)), authorize=authorize)

    @router.get("/annotation-templates")
    def templates():
        return {"items": a.templates_list(), "next_cursor": None}

    @router.get(P)
    def projects(cursor: str | None = None, limit: int = Query(50, ge=1, le=200), state: str | None = None):
        with c.store.read() as tx:
            return a.list_projects(tx, cursor, limit, state)

    @router.post(P)
    def create(body: Create, request: Request):
        return write(request, body, lambda tx, d: a.create(tx, **d), 202)

    @router.get(P + "/{pid}")
    def project(pid: str):
        with c.store.read() as tx:
            return a.project(tx, pid)

    @router.post(P + "/{pid}/activate")
    def activate(pid: str, body: Activate, request: Request):
        return write(request, body, lambda tx, d: a.transition(tx, pid, "activate", d))

    @router.post(P + "/{pid}/archive")
    def archive(pid: str, body: Revision, request: Request):
        return write(request, body, lambda tx, d: a.transition(tx, pid, "archive", d))

    @router.post(P + "/{pid}/restore")
    def restore(pid: str, body: Revision, request: Request):
        return write(request, body, lambda tx, d: a.transition(tx, pid, "restore", d))

    @router.post(P + "/{pid}/retry-prepare")
    def retry(pid: str, body: Revision, request: Request):
        return write(request, body, lambda tx, d: a.transition(tx, pid, "retry-prepare", d), 202)

    @router.post(P + "/{pid}/clone")
    def clone(pid: str, body: Clone, request: Request):
        return write(request, body, lambda tx, d: a.clone(tx, pid, d), 202)

    @router.get(P + "/{pid}/queries")
    def queries(pid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return a.page(a.queries(tx, pid), cursor, limit, [pid, a.base(tx, pid)["annotation_revision"]])

    @router.post(P + "/{pid}/queries")
    def add_query(pid: str, body: QueryData, request: Request):
        return write(request, body, lambda tx, d: a.add_query(tx, pid, d), 201)

    @router.post(P + "/{pid}/queries/{qid}/review")
    def review_query(pid: str, qid: str, body: QueryReview, request: Request):
        return write(request, body, lambda tx, d: a.review_query(tx, pid, qid, d))

    @router.post(P + "/{pid}/queries/{qid}/revise")
    def revise_query(pid: str, qid: str, body: QueryRevise, request: Request):
        return write(request, body, lambda tx, d: a.review_query(tx, pid, qid, d, True), 201)

    @router.get(P + "/{pid}/items")
    def items(
        pid: str,
        query_version: str | None = None,
        state: Literal["UNJUDGED", "GRADED", "SKIPPED"] | None = None,
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        with c.store.read() as tx:
            return a.items(tx, pid, query_version, state, cursor, limit)

    @router.get(P + "/{pid}/items/{iid}")
    def item(pid: str, iid: str):
        with c.store.read() as tx:
            return a.item(tx, pid, iid)

    @router.get(P + "/{pid}/items/{iid}/history")
    def history(pid: str, iid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return a.page(
                a.history(tx, pid, iid),
                cursor,
                limit,
                [pid, iid, a.one(tx, "items", item_id=iid)["revision"]],
            )

    @router.post(P + "/{pid}/items/{iid}/judgments")
    def judge(pid: str, iid: str, body: Judgment, request: Request):
        return write(
            request,
            body,
            lambda tx, d: a.judge(tx, pid, iid, d),
            201,
            lambda d: a.verify_preview(pid, d, iid=iid),
        )

    @router.post(P + "/{pid}/events/{eid}/correct")
    def correct(pid: str, eid: str, body: Judgment, request: Request):
        return write(
            request,
            body,
            lambda tx, d: a.event_action(tx, pid, eid, d, "CORRECT"),
            preflight=lambda d: a.verify_preview(pid, d, eid=eid),
        )

    @router.post(P + "/{pid}/events/{eid}/retract")
    def retract(pid: str, eid: str, body: ItemRevision, request: Request):
        return write(request, body, lambda tx, d: a.event_action(tx, pid, eid, d, "RETRACT"))

    @router.get(P + "/{pid}/position")
    def get_position(pid: str, view_session_id: str | None = None):
        with c.store.read() as tx:
            return a.get_position(tx, pid, view_session_id)

    @router.post(P + "/{pid}/position")
    def position(pid: str, body: Position, request: Request):
        return write(request, body, lambda tx, d: a.position(tx, pid, d))

    @router.get(P + "/{pid}/issues")
    def issues(
        pid: str,
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        state: Literal["OPEN", "RESOLVED", "DISMISSED"] | None = None,
    ):
        with c.store.read() as tx:
            return a.page(
                [r for r in a.issues(tx, pid) if not state or r["state"] == state],
                cursor,
                limit,
                [pid, state, a.base(tx, pid)["annotation_revision"]],
            )

    @router.post(P + "/{pid}/issues")
    def issue(pid: str, body: Issue, request: Request):
        return write(request, body, lambda tx, d: a.issue(tx, pid, d), 201)

    @router.post(P + "/{pid}/issues/{iid}/comments")
    def comment(pid: str, iid: str, body: Comment, request: Request):
        return write(request, body, lambda tx, d: a.issue_action(tx, pid, iid, d, True), 201)

    @router.post(P + "/{pid}/issues/{iid}/review")
    def review_issue(pid: str, iid: str, body: IssueReview, request: Request):
        return write(request, body, lambda tx, d: a.issue_action(tx, pid, iid, d))

    @router.get(P + "/{pid}/issues/{iid}/history")
    def issue_history(pid: str, iid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            rows = a.issue_history(tx, pid, iid)
            revision = a.one(tx, "issues", project_id=pid, issue_id=iid)["revision"]
            return a.page(rows, cursor, limit, [pid, iid, revision])

    from services.api.annotation_workbench import register_workbench

    register_workbench(router, c, write)
    from services.api.retrieval_plans import register_retrieval_plans

    register_retrieval_plans(router, c, write)
    from services.api.sealed_collection import register_sealed_collection

    register_sealed_collection(router, c, write)
    app.include_router(router)
