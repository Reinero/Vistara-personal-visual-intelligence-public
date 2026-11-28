"""Typed high-frequency requests shared by CLI and MCP; domain APIs remain authoritative."""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import Field, ValidationError, model_validator

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.catalog_query_types import CatalogRequest
from services.agent.client import OPERATIONS
from services.api.app import LibraryCreate
from services.api.scoped_ingest import Accept, Prepare, Revision, Tag
from services.api.tagging import Predict, Selection

Identity = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


class PredictionScope(StrictModel):
    selection: Literal["ALL_ACTIVE", "FIXED_SOURCES"]
    source_ids: list[Identity] = Field(default_factory=list, max_length=2)
    support: Literal["ANY", "ALL"] = "ANY"

    @model_validator(mode="after")
    def valid(self):
        if bool(self.source_ids) != (self.selection == "FIXED_SOURCES") or len(set(self.source_ids)) != len(
            self.source_ids
        ):
            raise ValueError("invalid source selection")
        return self


class Search(CatalogRequest):
    label_scope: Literal["CONFIRMED", "EFFECTIVE", "PREDICTED"] = "CONFIRMED"
    prediction_scope: PredictionScope | None = None
    limit: int = Field(default=50, ge=1, le=200, strict=True)

    @model_validator(mode="after")
    def scope(self):
        if self.label_scope == "CONFIRMED":
            self.prediction_scope = None
        elif self.prediction_scope is None:
            self.prediction_scope = PredictionScope(selection="ALL_ACTIVE")
        return self


class Page(StrictModel):
    cursor: str | None = Field(default=None, max_length=4096)
    limit: int = Field(default=50, ge=1, le=200, strict=True)


class Asset(StrictModel):
    asset_id: Identity


class Empty(StrictModel):
    pass


class ResolveTagName(StrictModel):
    alias: str = Field(min_length=1, max_length=512)


class RegisterLibrary(LibraryCreate):
    operation_key: Key


class PrepareImport(Prepare):
    operation_key: Key


class Preparation(StrictModel):
    preparation_id: Identity


class PreparationItems(Page, Preparation):
    pass


class CancelPreparation(Revision, Preparation):
    operation_key: Key


class AcceptImport(Accept):
    operation_key: Key


class Batches(Page):
    library_id: Identity | None = None
    state: str | None = Field(default=None, max_length=128)


class Batch(StrictModel):
    batch_id: Identity


class BatchItems(Page, Batch):
    view: Literal["files", "assets"] = "files"
    state: str | None = Field(default=None, max_length=128)
    error_code: str | None = Field(default=None, max_length=128)


class BatchControl(Revision, Batch):
    operation_key: Key


class TagBatch(Tag, Batch):
    operation_key: Key


class PreviewPrediction(Selection):
    # The typed convenience tool deliberately requires explicit asset IDs.
    asset_ids: list[Identity] = Field(min_length=1, max_length=200)
    library_scope: None = None


class PredictAssets(Predict):
    operation_key: Key


class Prediction(StrictModel):
    run_id: Identity


class Job(StrictModel):
    job_id: Identity


class JobItems(Page, Job):
    state: list[Literal["FAILED", "SKIPPED", "SUCCEEDED"]] = Field(default_factory=list, max_length=3)


class JobControl(Job):
    operation_key: Key


class ResolveOperation(StrictModel):
    operation: str
    path: dict[str, Identity] = Field(default_factory=dict)
    operation_key: Key


@dataclass(frozen=True)
class Tool:
    model: type[StrictModel]
    operation: str
    description: str
    path_fields: tuple[str, ...] = ()
    query: bool = False


EXCLUSION_REPORTING = (
    "For an exclusion answer, state three separate facts before the samples: (1) what the published tags support, "
    "(2) how many whole-query results are UNKNOWN and omitted (query_unknown_count), and (3) whether the "
    "listed images were visually checked. Check that the requested NOT branch is true for each sample, even "
    "inside an OR. For composite exclusions follow the child expression; for atoms inspect source_truths, "
    "projection_coverage and relevant source_reasons. Attribute non-detection only to READY, unsuppressed "
    "sources returning false. Keep the requested filter; filenames are identifiers, not extra exclusion evidence. "
    "Example for a tag-only snow search: '模型标签筛选：已覆盖的来源未检出积雪标签。"
    "另有 4 张判断未知，未纳入结果。这些图未逐张目视核验。' Replace these facts with actual evidence. "
    "Use this evidence boundary even if the user says 'nothing visible'. When they explicitly require visual "
    "confirmation, report only what you actually inspected and at what resolution. If the available tools give "
    "only labels or JSON/Base64, say that visual confirmation is unavailable and offer tag-filtered candidates."
)


SEARCH_GUIDANCE = (
    'Search one page. For three examples start with filters={}, label_scope="EFFECTIVE", limit=3, '
    'and filter_query canonical:concept_slug or raw_tag:"label_name" after lookup. AND, OR, NOT and parentheses '
    "combine atoms; canonical:a AND NOT canonical:b uses placeholder slugs. Get active source IDs from "
    "pvi_call source_set_state; use model_sources for display names and availability. For one active model use PREDICTED and "
    'prediction_scope={"selection":"FIXED_SOURCES","source_ids":["SOURCE_ID"],"support":"ANY"}. '
    'For common support use PREDICTED and support="ALL" with FIXED_SOURCES and selected IDs, or ALL_ACTIVE and []. '
    "Use items[].display_name or asset_id; v3 matched_evidence gives positive label evidence (raw_tag and "
    "source_id for model entries). Use match_explanation for per-condition truth, including NOT. Only TRUE "
    "expressions match; query_unknown_count counts UNKNOWN expressions in v3. "
    "Stop once the requested sample is supported; follow next_cursor with the same filters and scope before "
    "claiming a complete result. Deduplicate by asset_id and restart pagination if a cursor is stale. "
    + EXCLUSION_REPORTING
)


TOOLS = {
    "pvi_resolve_tag_name": Tool(
        ResolveTagName,
        "resolve_tag_name",
        "Resolve the user's exact tag name or stored alias. RESOLVED returns the concept slug and USER or CATALOGUE "
        "origin. Use canonical:<slug> when that meaning matches the request. If plausible meanings change which "
        "images qualify, ask a short clarifying question before choosing, even if one meaning resolves. "
        "UNREGISTERED is a lookup miss, not zero images. For a clear paraphrase inspect pvi_call concepts; "
        "for an unmapped model label inspect model_label_catalogue before using an exact raw_tag query.",
        query=True,
    ),
    "pvi_libraries": Tool(
        Empty, "libraries", "List registered local roots and revisions; registration is not import."
    ),
    "pvi_source_context": Tool(
        Empty,
        "source_context",
        "Read current active model-source identity for explicit batch tagging or IMPORT_AND_TAGS.",
    ),
    "pvi_search": Tool(
        Search,
        "search",
        SEARCH_GUIDANCE,
    ),
    "pvi_asset": Tool(
        Asset,
        "asset",
        "Read asset detail; metadata does not prove original-path availability.",
        ("asset_id",),
    ),
    "pvi_thumbnail": Tool(
        Asset,
        "thumbnail",
        "Read existing PNG thumbnail, at most 1MiB. No original, download URL or model input.",
        ("asset_id",),
    ),
    "pvi_register_library": Tool(
        RegisterLibrary,
        "register_library",
        "Register a local root; does not import files. Persist operation_key first.",
    ),
    "pvi_prepare_import": Tool(
        PrepareImport,
        "prepare_import",
        "Freeze explicit file/directory selection; poll preparation to READY, inspect manifest before accepting.",
    ),
    "pvi_preparation": Tool(
        Preparation,
        "preparation",
        "Read preparation state, revision and manifest identity.",
        ("preparation_id",),
    ),
    "pvi_preparation_items": Tool(
        PreparationItems,
        "preparation_items",
        "Read one frozen manifest page; never accept before reviewing scope.",
        ("preparation_id",),
        True,
    ),
    "pvi_cancel_preparation": Tool(
        CancelPreparation,
        "cancel_preparation",
        "Request cancellation at expected_revision; poll acknowledgement, not just this response.",
        ("preparation_id",),
    ),
    "pvi_accept_import": Tool(
        AcceptImport,
        "accept_import",
        "Accept reviewed READY preparation with exact revision/hash. IMPORT_AND_TAGS also binds source context. Enqueue is not completion.",
    ),
    "pvi_batches": Tool(
        Batches,
        "batches",
        "List one batch page; keep original filters; live changes can invalidate cursors.",
        query=True,
    ),
    "pvi_batch": Tool(
        Batch,
        "batch",
        "Read separate ingest, tagging and publication states and per-source failures.",
        ("batch_id",),
    ),
    "pvi_batch_items": Tool(
        BatchItems,
        "batch_items",
        "Read one files/assets result page. Live results may invalidate cursor; never silently restart.",
        ("batch_id",),
        True,
    ),
    "pvi_cancel_batch": Tool(
        BatchControl,
        "cancel_batch",
        "Request batch cancellation with expected_revision; keep polling ingest/tag/publication until acknowledged.",
        ("batch_id",),
    ),
    "pvi_retry_batch": Tool(
        BatchControl,
        "retry_batch",
        "Retry original failed batch at current revision. Refresh after revision conflict; a new retry intent needs a new key.",
        ("batch_id",),
    ),
    "pvi_tag_batch": Tool(
        TagBatch,
        "tag_batch",
        "Tag successful assets of this batch with explicit current source context; poll all stages.",
        ("batch_id",),
    ),
    "pvi_preview_prediction": Tool(
        PreviewPrediction,
        "preview_prediction",
        "Preview at most 200 explicit asset IDs for one profile; inspect eligibility before predict.",
    ),
    "pvi_predict": Tool(
        PredictAssets,
        "predict",
        "Start prediction for exact preview/catalog revision. Does not publish source set; poll run/job.",
    ),
    "pvi_prediction": Tool(
        Prediction,
        "prediction",
        "Read a prediction run. Completed model output is distinct from EFFECTIVE publication.",
        ("run_id",),
    ),
    "pvi_jobs": Tool(
        Page, "jobs", "List one page of jobs; no automatic polling or bulk accumulation.", query=True
    ),
    "pvi_job": Tool(
        Job,
        "job",
        "Read task state and available_actions; cancellation request is not terminal acknowledgement.",
        ("job_id",),
    ),
    "pvi_job_items": Tool(
        JobItems,
        "job_items",
        "Read one page of job item results with original state filter.",
        ("job_id",),
        True,
    ),
    "pvi_cancel_job": Tool(
        JobControl,
        "cancel_job",
        "Request cancellation of a generic task. Owner-specific tasks require original batch/selection controls.",
        ("job_id",),
    ),
    "pvi_retry_job": Tool(
        JobControl,
        "retry_job",
        "Retry eligible generic task, returning new job_id. Never substitute for batch retry or reprepare; preserve domain rejection.",
        ("job_id",),
    ),
    "pvi_resolve_operation": Tool(
        ResolveOperation,
        "resolve",
        "Resolve original allowed write operation/path/key after RESULT_UNKNOWN. NOT_FOUND is not permission for a new intent; replay identical request/key.",
    ),
}


def describe_tools():
    return {
        "contract_version": 1,
        "tools": {
            name: {
                "description": tool.description,
                "input_schema": tool.model.model_json_schema(),
                "operation": tool.operation,
                "requires_operation_key": OPERATIONS[tool.operation].write,
            }
            for name, tool in TOOLS.items()
        },
    }


class AgentTools:
    def __init__(self, client):
        self.client = client

    def call(self, name, request):
        if name not in TOOLS:
            raise PVIError("AGENT_TOOL_UNKNOWN", "Use tools to discover typed requests", 422)
        tool = TOOLS[name]
        try:
            args = tool.model.model_validate(request).model_dump(mode="json")
        except ValidationError as exc:
            # No input values or arbitrary secrets in validation errors.
            raise PVIError("AGENT_TOOL_INVALID", "Request does not match the tool input schema", 422) from exc
        if name == "pvi_resolve_operation":
            operation = OPERATIONS.get(args["operation"])
            if operation is None or not operation.write:
                raise PVIError("AGENT_OPERATION_INVALID", "Resolve an allowed write operation", 422)
            route = self.client.route(operation, args["path"])
            return self.client.call(
                "resolve",
                body={"method": operation.method, "path": route, "idempotency_key": args["operation_key"]},
            )
        path = {field: args.pop(field) for field in tool.path_fields}
        key = args.pop("operation_key", None)
        if tool.operation == "predict" and args.get("cache_only") is False:
            # Preserve the request hash for existing typed prediction intents.
            args.pop("cache_only")
        if name == "pvi_thumbnail":
            return self.client.thumbnail(path["asset_id"])
        if tool.query:
            return self.client.call(
                tool.operation, path=path, query={k: v for k, v in args.items() if v is not None}
            )
        op = OPERATIONS[tool.operation]
        return self.client.call(
            tool.operation, path=path, body=args if op.method == "POST" else None, operation_key=key
        )
