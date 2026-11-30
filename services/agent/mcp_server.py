from typing import Annotated, Any, Literal

from pydantic import Field

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.kernel.types import PVIError
from services.agent.client import OPERATIONS, describe_operations
from services.agent.tools import SEARCH_GUIDANCE, TOOLS, AgentTools, PredictionScope

SEARCH_INSTRUCTIONS = (
    "For image search, start with the registered search and name-resolution tools. Their inputs are sufficient "
    "for routine searches; fetch the full API schema only for an unfamiliar operation or unresolved input error. "
    "Clarify materially different meanings before committing to one. For a clear term absent from the Chinese "
    "vocabulary, check concepts or look up the exact raw model label. Keep relations intact: for someone holding "
    "an umbrella, check a holding_umbrella relation label in the catalogue; separate holding and umbrella labels "
    "cannot establish that relationship. Use search-result filenames and label evidence. Use no image reads for "
    "routine tag samples. If visual inspection is needed and pvi_thumbnail is advertised, use it once per asset; "
    "generic Base64 text is not visual proof. For exclusion requests, use the pvi_search evidence format: "
    "published tag judgment, unknown coverage, and a separate visual-inspection status. Do not use thumbnails "
    "to silently turn a model-filtered exclusion into a claim of visual absence. "
    'For mood or composition check capabilities.features["search.visual"].available; '
    "if unavailable, label tag-derived examples as approximate or ask for a concrete visual feature."
)


def create_server(client, *, read_only=False, external=False, **settings):
    from mcp.server.fastmcp import FastMCP

    instructions = SEARCH_INSTRUCTIONS
    if not read_only:
        instructions += (
            " Import is prepare -> poll -> explicit accept. Preserve operation_key before each write. "
            "RESULT_UNKNOWN requires resolve of the original key. Tagging uses fixed selections or a confirmed "
            "batch source context. Never infer completion from enqueue."
        )
    if external:
        instructions = ("Search the authorized Vistara-pvi project. List collections, resolve labels, search, "
                        "inspect asset metadata, or request an authenticated original-file download.")
    server = FastMCP("Vistara-pvi" if external else "PVI backend", instructions=instructions, **settings)
    typed = AgentTools(client)
    allowed = set(OPERATIONS)
    if external:
        allowed = {"libraries", "resolve_tag_name", "search", "asset"}
    elif read_only:
        allowed = {name for name, op in OPERATIONS.items() if not op.write and name != "resolve"}

    def internal_tool(fn):
        if not external:
            server.add_tool(fn)
        return fn

    def invoke(operation, **kwargs):
        try:
            if (read_only or external) and operation not in allowed:
                raise PVIError("READ_ONLY", "This MCP connection only permits read operations", 403)
            return {"ok": True, "result": client.call(operation, **kwargs)}
        except PVIError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}}

    @internal_tool
    def pvi_readiness(check_models: bool = False) -> dict:
        """Diagnose configuration, database, worker and model readiness, even offline. Explicit check hashes files, never infers."""
        try:
            return {"ok": True, "result": client.diagnose(check_models)}
        except PVIError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": exc.message}}

    @internal_tool
    def pvi_operations() -> dict:
        """List the allowed API operations, paths and write-key requirements."""
        return {name: op for name, op in describe_operations().items() if name in allowed}

    @internal_tool
    def pvi_call(
        operation: str,
        body: dict[str, Any] | None = None,
        path: dict[str, str] | None = None,
        query: dict[str, Any] | None = None,
        operation_key: str | None = None,
    ) -> dict:
        """Call an allowed PVI operation. For search support use capabilities, source_set_state, concepts, model_sources,
        or predictors with just an operation name. To verify a raw model label, use predictors to get
        a fingerprint, then pass operation="model_label_catalogue", path={"fingerprint":"MODEL_FP"},
        query={"q":"holding_umbrella","exact":true} (illustrative raw label and placeholder fingerprint).
        Use exact=false for substring discovery, then verify a returned raw_tag. include_hits is optional.
        Follow next_cursor before treating concept, source or vocabulary lists as complete. Get schema
        only if a request shape is unclear. For asynchronous operations check jobs for completion.
        """
        return invoke(operation, body=body, path=path, query=query, operation_key=operation_key)

    @server.tool(description=SEARCH_GUIDANCE)
    def pvi_search(
        filters: BrowseFilters,
        filter_query: Annotated[str | None, Field(max_length=4096)] = None,
        label_scope: Literal["CONFIRMED", "EFFECTIVE", "PREDICTED"] = "CONFIRMED",
        cursor: Annotated[str | None, Field(max_length=256)] = None,
        limit: Annotated[int, Field(ge=1, le=200, strict=True)] = 50,
        prediction_scope: PredictionScope | None = None,
    ) -> dict:
        try:
            result = typed.call(
                "pvi_search",
                {
                    "filters": filters.model_dump(mode="json"),
                    "filter_query": filter_query,
                    "query_schema_version": 3,
                    "label_scope": label_scope,
                    "prediction_scope": prediction_scope.model_dump() if prediction_scope else None,
                    "cursor": cursor,
                    "limit": limit,
                },
            )
            return {"ok": True, "result": result}
        except PVIError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}}

    def make_tool(name):
        def execute(request):
            try:
                return {"ok": True, "result": typed.call(name, request.model_dump(mode="json"))}
            except PVIError as exc:
                return {
                    "ok": False,
                    "error": {"code": exc.code, "message": exc.message, "details": exc.details},
                }

        execute.__annotations__ = {"request": TOOLS[name].model, "return": dict}
        return execute

    for name, spec in TOOLS.items():
        if name not in {"pvi_search", "pvi_thumbnail"} and spec.operation in allowed:
            description = spec.description
            if external:
                description = {
                    "pvi_libraries": "List enabled collections in the authorized project.",
                    "pvi_asset": "Get visible image metadata without local filesystem paths.",
                    "pvi_resolve_tag_name": "Resolve a tag name or alias before searching.",
                }[name]
            server.add_tool(make_tool(name), name=name, description=description)

    # A thumbnail is native MCP image content, never an authenticated URL.
    @internal_tool
    def pvi_thumbnail(request: TOOLS["pvi_thumbnail"].model):
        """Read one existing PNG thumbnail (at most 1MiB). No original image or model input."""
        import json

        from mcp.types import CallToolResult, ImageContent, TextContent

        result = invoke("thumbnail", path={"asset_id": request.asset_id})
        if not result["ok"]:
            return CallToolResult(isError=True, content=[TextContent(type="text", text=json.dumps(result))])
        data = result["result"]
        metadata = {k: v for k, v in data.items() if k != "data_base64"}
        return CallToolResult(
            content=[
                TextContent(type="text", text=json.dumps({"ok": True, "result": metadata})),
                ImageContent(type="image", data=data["data_base64"], mimeType=data["mime_type"]),
            ]
        )

    if external:
        @server.tool()
        def pvi_original(request: TOOLS["pvi_asset"].model) -> dict:
            """Get the exact original file descriptor and authenticated download path for a visible asset."""
            try:
                return {"ok": True, "result": client.original_info(request.asset_id)}
            except PVIError as exc:
                return {"ok": False, "error": {"code": exc.code, "message": exc.message}}

    return server
