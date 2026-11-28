"""Metadata-only C01 routes; never return sealed queries or create TEST projects."""

from fastapi import Body, Query, Request
from pydantic import Field

from pvi_core.kernel.types import PVIError
from services.api.annotations import AnnotationBody


class PlanCreate(AnnotationBody):
    batch_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    baseline_id: str = Field(min_length=1)


class PlanLock(AnnotationBody):
    expected_revision: int = Field(ge=1)


class RegisterBatch(AnnotationBody):
    source_id: str
    source_version: str


class OpenProject(AnnotationBody):
    expected_revision: int | None = Field(default=None, ge=1)
    confirm_reservation: bool = False


class Execute(AnnotationBody):
    snapshot_id: str | None = None
    expected_plan_revision: int | None = Field(default=None, ge=1)
    confirm_consumption: bool = False
    previous_execution_id: str | None = None
    revision_reason: str = Field(default="", max_length=2000)


class ExecutionAction(AnnotationBody):
    expected_job_id: str = Field(min_length=1)


def register_retrieval_plans(router, c, write):
    plans = c.retrieval_plans
    sealed = c.sealed_access

    @router.get("/retrieval-sources")
    def sources():
        with c.store.read() as tx:
            return {"items": sealed.source_views(tx), "next_cursor": None}

    @router.post("/retrieval-batches")
    def register(body: RegisterBatch, request: Request):
        return write(
            request,
            body,
            lambda tx, d: sealed.register(tx, d),
            201,
            preflight=sealed.register_preflight,
            preflight_key="_verified_pool",
        )

    @router.get("/retrieval-batches")
    def batches(cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            rows = plans.batches(tx)
            return c.annotations.page(rows, cursor, limit, ["retrieval-batches", rows])

    @router.get("/retrieval-plans")
    def list_plans(cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            rows = plans.plans(tx)
            return c.annotations.page(rows, cursor, limit, ["retrieval-plans", rows])

    @router.post("/retrieval-plans")
    def create(body: PlanCreate, request: Request):
        return write(request, body, lambda tx, d: c.evaluation_workflows.create_retrieval_plan(tx, d), 201)

    @router.get("/retrieval-plans/{pid}")
    def detail(pid: str):
        with c.store.read() as tx:
            return plans.view(tx, pid)

    @router.post("/retrieval-plans/{pid}/lock")
    def lock(pid: str, body: PlanLock, request: Request):
        return write(
            request,
            body,
            lambda tx, d: c.evaluation_workflows.lock_retrieval_plan(tx, pid, d["expected_revision"]),
        )

    @router.post("/retrieval-plans/{pid}/annotation-project")
    def open_project(pid: str, request: Request, body: OpenProject | None = Body(default=None)):
        # Preserve C01's explicit refusal for unverified legacy batches.
        with c.store.read() as tx:
            sealed.controlled(tx, pid)
        if body is None or body.expected_revision is None:
            raise PVIError("VALIDATION_ERROR", "请确认预约及计划版本", 422)

        def preflight(data):
            proof = sealed.open_preflight(pid, data)
            # A previously opened workspace must stay recoverable without vision.
            with c.store.read() as tx:
                opened = plans.repo.rows(tx, "project_links", plan_id=pid)
            if not opened:
                c.evaluation_workflows.verify_retrieval_pool(pid)
            return proof

        return write(
            request,
            body,
            lambda tx, d: sealed.open(tx, pid, d),
            201,
            preflight=preflight,
            preflight_key="_verified_pool",
        )

    @router.get("/retrieval-plans/{pid}/annotation-project")
    def sealed_project(pid: str):
        with c.store.read() as tx:
            return sealed.view(tx, pid)

    @router.get("/retrieval-plans/{pid}/annotation-project/items")
    def sealed_items(
        pid: str, query_version: str, cursor: str | None = None, limit: int = Query(12, ge=1, le=200)
    ):
        with c.store.read() as tx:
            return sealed.items(tx, pid, query_version, cursor, limit)

    @router.post("/retrieval-plans/{pid}/run")
    def execute(pid: str, body: Execute, request: Request):
        if not c.sealed_execution.enabled:
            raise PVIError("TEST_ANNOTATION_NOT_IMPLEMENTED", "封存执行开关未开启", 503)

        def preflight(_):
            with c.store.read() as tx:
                c.sealed_execution.writable(tx, pid)
            c.evaluation_workflows.verify_retrieval_pool(pid)

        return write(
            request,
            body,
            lambda tx, d: c.sealed_execution.queue(tx, pid, d),
            202,
            preflight=preflight,
            authorize=lambda tx: c.sealed_execution.authorize(tx, pid),
        )

    @router.get("/retrieval-plans/{pid}/execution")
    def execution(pid: str):
        with c.store.read() as tx:
            return c.sealed_execution.overview(tx, pid)

    @router.get("/retrieval-plans/{pid}/execution-runs/{eid}")
    def report(pid: str, eid: str):
        with c.store.read() as tx:
            return c.sealed_execution.report(tx, pid, eid)

    @router.post("/retrieval-plans/{pid}/execution-runs/{eid}/retry")
    def retry_execution(pid: str, eid: str, body: ExecutionAction, request: Request):
        return write(
            request,
            body,
            lambda tx, d: c.sealed_execution.retry(tx, pid, eid, d["expected_job_id"]),
            202,
            authorize=lambda tx: c.sealed_execution.authorize(tx, pid),
        )

    @router.post("/retrieval-plans/{pid}/execution-runs/{eid}/cancel")
    def cancel_execution(pid: str, eid: str, body: ExecutionAction, request: Request):
        return write(
            request,
            body,
            lambda tx, d: c.sealed_execution.cancel(tx, pid, eid, d["expected_job_id"]),
            authorize=lambda tx: c.sealed_execution.authorize(tx, pid),
        )
