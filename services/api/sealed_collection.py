from typing import Literal

from fastapi import Query, Request
from pydantic import Field

from pvi_core.evaluation.sealed_collection import PlanAnnotations
from services.api.annotations import (
    AnnotationBody,
    Comment,
    Issue,
    IssueReview,
    ItemRevision,
    Judgment,
    Position,
)


class Confirmation(AnnotationBody):
    expected_confirmation_revision: int = Field(ge=0)
    decision: Literal["CONFIRM", "RETRACT", "REQUIRES_NEW_VERSION"]
    note: str = Field(default="", max_length=2000)


class Freeze(AnnotationBody):
    expected_annotation_revision: int = Field(ge=1)


def register_sealed_collection(router, c, write):
    root = "/retrieval-plans/{plan}/collection"

    def service(plan):
        return PlanAnnotations(c.sealed_access, plan)

    def read(plan, fn):
        a = service(plan)
        with c.store.read() as tx:
            pid = a.context(tx)["project_id"]
            return fn(a, tx, pid)

    def change(plan, request, body, fn, status=200, preview=None, snapshot=False):
        a = service(plan)

        def action(tx, data):
            return fn(a, tx, a.context(tx)["project_id"], data)

        def preflight(data):
            with c.store.read() as tx:
                pid = a.context(tx)["project_id"]
            if snapshot:
                return a.freeze_preflight(data)
            return a.verify_preview(pid, data, **preview)

        return write(
            request,
            body,
            action,
            status,
            preflight if preview is not None or snapshot else None,
            "_verified_pool" if snapshot else "_verified_preview",
            authorize=a.context,
        )

    @router.get(root)
    def overview(plan: str):
        return read(
            plan,
            lambda a, tx, pid: {
                "project": {**a.project(tx, pid), "execution_available": c.sealed_execution.enabled},
                "queries": a.queries(tx, pid),
                "issues": a.issues(tx, pid),
                "snapshots": a.snapshots(tx, pid),
                "blockers": a.blockers(tx, pid),
            },
        )

    @router.post(root + "/queries/{qid}/confirm")
    def confirm(plan: str, qid: str, body: Confirmation, request: Request):
        return change(plan, request, body, lambda a, tx, pid, d: a.confirm_query(tx, pid, qid, d))

    @router.get(root + "/items")
    def items(
        plan: str,
        query_version: str | None = None,
        state: Literal["UNJUDGED", "GRADED", "SKIPPED"] | None = None,
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        return read(plan, lambda a, tx, pid: a.items(tx, pid, query_version, state, cursor, limit))

    @router.get(root + "/items/{iid}")
    def item(plan: str, iid: str):
        return read(plan, lambda a, tx, pid: a.item(tx, pid, iid))

    @router.get(root + "/items/{iid}/history")
    def history(plan: str, iid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return read(
            plan,
            lambda a, tx, pid: a.page(
                a.history(tx, pid, iid), cursor, limit, [plan, iid, a.item(tx, pid, iid)["revision"]]
            ),
        )

    @router.post(root + "/items/{iid}/judgments")
    def judge(plan: str, iid: str, body: Judgment, request: Request):
        return change(plan, request, body, lambda a, tx, pid, d: a.judge(tx, pid, iid, d), 201, {"iid": iid})

    @router.post(root + "/events/{eid}/correct")
    def correct(plan: str, eid: str, body: Judgment, request: Request):
        return change(
            plan,
            request,
            body,
            lambda a, tx, pid, d: a.event_action(tx, pid, eid, d, "CORRECT"),
            preview={"eid": eid},
        )

    @router.post(root + "/events/{eid}/retract")
    def retract(plan: str, eid: str, body: ItemRevision, request: Request):
        return change(plan, request, body, lambda a, tx, pid, d: a.event_action(tx, pid, eid, d, "RETRACT"))

    @router.get(root + "/position")
    def position(plan: str, view_session_id: str | None = None):
        return read(plan, lambda a, tx, pid: a.get_position(tx, pid, view_session_id))

    @router.post(root + "/position")
    def save_position(plan: str, body: Position, request: Request):
        return change(plan, request, body, lambda a, tx, pid, d: a.position(tx, pid, d))

    @router.post(root + "/issues")
    def issue(plan: str, body: Issue, request: Request):
        return change(plan, request, body, lambda a, tx, pid, d: a.issue(tx, pid, d), 201)

    @router.post(root + "/issues/{iid}/comments")
    def comment(plan: str, iid: str, body: Comment, request: Request):
        return change(plan, request, body, lambda a, tx, pid, d: a.issue_action(tx, pid, iid, d, True), 201)

    @router.post(root + "/issues/{iid}/review")
    def review(plan: str, iid: str, body: IssueReview, request: Request):
        return change(plan, request, body, lambda a, tx, pid, d: a.issue_action(tx, pid, iid, d))

    @router.get(root + "/issues/{iid}/history")
    def issue_history(plan: str, iid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return read(
            plan,
            lambda a, tx, pid: a.page(
                a.issue_history(tx, pid, iid),
                cursor,
                limit,
                [plan, iid, a.one(tx, "issues", project_id=pid, issue_id=iid)["revision"]],
            ),
        )

    @router.post(root + "/snapshots")
    def freeze(plan: str, body: Freeze, request: Request):
        return change(plan, request, body, lambda a, tx, pid, d: a.freeze(tx, pid, d), 201, snapshot=True)

    @router.get(root + "/snapshots/{sid}")
    def snapshot(plan: str, sid: str):
        return read(plan, lambda a, tx, pid: a.snapshot(tx, pid, sid))
