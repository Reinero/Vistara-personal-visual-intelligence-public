from typing import Literal

from fastapi import Query, Request
from pydantic import Field, model_validator

from services.api.annotations import AnnotationBody


class ClusterRevision(AnnotationBody):
    expected_cluster_revision: int = Field(ge=0)


class ClusterChange(ClusterRevision):
    operation: Literal["MERGE", "SPLIT", "MOVE"]
    group_ids: list[str] | None = None
    group_id: str | None = None
    partitions: list[list[str]] | None = None
    asset_ids: list[str] | None = None
    target_group_id: str | None = None

    @model_validator(mode="after")
    def operation_fields(self):
        fields = {
            "group_ids": self.group_ids,
            "group_id": self.group_id,
            "partitions": self.partitions,
            "asset_ids": self.asset_ids,
            "target_group_id": self.target_group_id,
        }
        required = {
            "MERGE": {"group_ids"},
            "SPLIT": {"group_id", "partitions"},
            "MOVE": {"asset_ids", "target_group_id"},
        }[self.operation]
        if any(fields[k] is None for k in required) or any(
            fields[k] is not None for k in fields.keys() - required
        ):
            raise ValueError("只提供当前分组操作所需字段")
        return self


class PairReview(AnnotationBody):
    expected_pair_revision: int = Field(ge=0)
    decision: Literal["SAME", "DIFFERENT", "UNSURE"]


class AssetReview(AnnotationBody):
    expected_review_revision: int = Field(ge=0)
    reviewed: bool


class SnapshotCreate(ClusterRevision):
    expected_annotation_revision: int = Field(ge=1)


class RankCreate(AnnotationBody):
    snapshot_id: str
    candidate_ids: list[str] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def unique(self):
        if len(self.candidate_ids) != len(set(self.candidate_ids)):
            raise ValueError("候选不能重复")
        return self


class ReportCreate(AnnotationBody):
    snapshot_id: str
    registered_candidate_ids: list[str] = Field(min_length=1, max_length=4)
    ranking_run_id: str | None = None

    @model_validator(mode="after")
    def unique(self):
        if len(self.registered_candidate_ids) != len(set(self.registered_candidate_ids)):
            raise ValueError("候选不能重复")
        return self


class Empty(AnnotationBody):
    pass


def register_workbench(router, c, write):
    w = c.evaluation
    a = c.annotations
    P = "/annotation-projects"

    @router.get(P + "/{pid}/clusters")
    def groups(pid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            value = w.grouping(tx, pid)
            return {
                **value,
                **a.page(value["items"], cursor, limit, [pid, value["cluster_revision"]]),
                "compute_available": w.compute,
            }

    @router.post(P + "/{pid}/clusters/prepare")
    def prepare(pid: str, body: Empty, request: Request):
        return write(request, body, lambda tx, d: {"job_id": w.queue_candidates(tx, pid)["job_id"]}, 202)

    @router.get(P + "/{pid}/clusters/history")
    def group_history(pid: str, cursor: str | None = None, limit: int = Query(20, ge=1, le=100)):
        with c.store.read() as tx:
            return a.page(
                w.cluster_history(tx, pid), cursor, limit, [pid, a.base(tx, pid)["cluster_revision"]]
            )

    @router.post(P + "/{pid}/clusters/revise")
    def revise(pid: str, body: ClusterChange, request: Request):
        return write(request, body, lambda tx, d: w.revise_clusters(tx, pid, d))

    @router.post(P + "/{pid}/clusters/confirm")
    def confirm(pid: str, body: ClusterRevision, request: Request):
        return write(request, body, lambda tx, d: w.confirm(tx, pid, d))

    @router.get(P + "/{pid}/cluster-candidates")
    def pairs(
        pid: str,
        state: Literal["PENDING", "SAME", "DIFFERENT", "UNSURE"] | None = None,
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        with c.store.read() as tx:
            return a.page(
                w.candidates(tx, pid, state), cursor, limit, [pid, state, a.base(tx, pid)["cluster_revision"]]
            )

    @router.post(P + "/{pid}/cluster-candidates/{pair_id}/review")
    def review_pair(pid: str, pair_id: str, body: PairReview, request: Request):
        return write(
            request,
            body,
            lambda tx, d: w.review_pair(tx, pid, pair_id, d),
            preflight=lambda d: w.verify_pair_previews(pid, pair_id, d),
        )

    @router.post(P + "/{pid}/assets/{aid}/review")
    def review_asset(pid: str, aid: str, body: AssetReview, request: Request):
        return write(
            request,
            body,
            lambda tx, d: w.review_asset(tx, pid, aid, d),
            preflight=lambda d: w.verify_member_preview(pid, aid, d),
        )

    @router.get(P + "/{pid}/snapshots")
    def snapshots(pid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return a.page(w.snapshots(tx, pid), cursor, limit, pid)

    @router.get(P + "/{pid}/snapshots/{sid}")
    def snapshot(pid: str, sid: str):
        with c.store.read() as tx:
            return w.snapshot(tx, pid, sid)

    @router.post(P + "/{pid}/snapshots")
    def freeze(pid: str, body: SnapshotCreate, request: Request):
        return write(
            request,
            body,
            lambda tx, d: w.snapshot_create(tx, pid, d),
            201,
            preflight=lambda d: w.snapshot_preflight(pid, d),
            preflight_key="_verified_pool",
        )

    @router.get("/retrieval-candidates")
    def retrieval_candidates(cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        a.available()
        with c.store.read() as tx:
            return a.page(c.search.retrieval_candidates(tx), cursor, limit, "retrieval-candidates")

    @router.get(P + "/{pid}/ranking-runs")
    def runs(pid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return a.page(w.runs(tx, pid), cursor, limit, pid)

    @router.post(P + "/{pid}/ranking-runs")
    def rank(pid: str, body: RankCreate, request: Request):
        return write(request, body, lambda tx, d: c.evaluation_workflows.queue_rank(tx, pid, d), 202)

    @router.get(P + "/{pid}/ranking-runs/{rid}")
    def run(pid: str, rid: str):
        with c.store.read() as tx:
            return w.run_view(tx, pid, rid)

    @router.get(P + "/{pid}/reports")
    def reports(pid: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return a.page(w.reports(tx, pid), cursor, limit, pid)

    @router.post(P + "/{pid}/reports")
    def report_create(pid: str, body: ReportCreate, request: Request):
        return write(request, body, lambda tx, d: w.queue_report(tx, pid, d), 202)

    @router.get(P + "/{pid}/reports/{rid}")
    def report(pid: str, rid: str):
        with c.store.read() as tx:
            return w.report(tx, pid, rid)
