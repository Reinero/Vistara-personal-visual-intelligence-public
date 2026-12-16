from typing import Literal
from uuid import UUID

from fastapi import Query, Request
from pydantic import Field, StrictBool

from pvi_core.jobs import paused_permit
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.collection_tag_operation import KIND, accept, command, detail


class Start(StrictModel):
    auto_publish: StrictBool = False


class Command(StrictModel):
    action: Literal["approve", "cancel", "review", "stage_review", "return_to_scan"]
    approval: str | None = Field(None, max_length=64)


class Permit(StrictModel):
    stage: Literal["prepare_files", "import_only", "tags", "publish"]
    seconds: int = Field(default=900, ge=1, le=3600)
    files: list[str] = Field(default_factory=list, max_length=200)
    manifest_hash: str | None = Field(default=None, max_length=64)
    approval: str | None = Field(default=None, max_length=64)
    import_batch_id: UUID | None = None


def register_tag_operations(app, c, mutate):
    @app.post("/api/jobs/{identity}/paused-permit")
    def permit_job(identity: UUID, body: Permit, request: Request):
        return mutate(
            request,
            lambda tx: (
                200,
                paused_permit.grant(
                    c.jobs,
                    tx,
                    str(identity),
                    body.stage,
                    body.seconds,
                    body.files,
                    body.manifest_hash,
                    body.approval,
                    str(body.import_batch_id) if body.import_batch_id else None,
                ),
            ),
        )

    @app.get("/api/system/paused-permit")
    def permit_status():
        with c.store.read() as tx:
            permit = paused_permit.current(tx, c.store.epoch(tx))
            return {
                "background_paused": c.jobs.background_paused(tx),
                "permit": permit if permit and paused_permit.eligible(c.jobs, tx, permit) else None,
            }

    @app.post("/api/collections/{library_id}/tag-operations")
    def start(library_id: UUID, request: Request, body: Start | None = None):
        return mutate(request, lambda tx: (202, accept(
            c, tx, str(library_id), auto_publish=bool(body and body.auto_publish),
        )))

    @app.get("/api/collections/{library_id}/tag-operations/latest")
    def latest(library_id: UUID):
        with c.store.read() as tx:
            identity = tx.connection.exec_driver_sql(
                """SELECT job_id FROM jobs WHERE kind=?
                AND json_extract(payload_json,'$.library_id')=? ORDER BY rowid DESC LIMIT 1""",
                (KIND, str(library_id)),
            ).scalar()
            return {"operation_id": identity}

    @app.get("/api/tag-operations/{identity}")
    def status(identity: UUID, after: str = Query("", max_length=128)):
        with c.store.read() as tx:
            return detail(c, tx, str(identity), after)

    @app.post("/api/tag-operations/{identity}/command")
    def control(identity: UUID, body: Command, request: Request):
        return mutate(request, lambda tx: (202, command(c, tx, str(identity), body.action, body.approval)))
