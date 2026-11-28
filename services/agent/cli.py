import json
from pathlib import Path

import typer

from pvi_core.kernel.types import PVIError
from services.agent.client import AgentClient, describe_operations
from services.agent.diagnostics import load_agent_settings
from services.agent.tag_cli import app as tag_app
from services.agent.tools import AgentTools, describe_tools

app = typer.Typer(help="JSON API client for agents; API and worker must already be running.")
app.add_typer(tag_app, name="tag")


@app.command("connection")
def connection_info(config: Path = typer.Option(...)):
    """Print a portable stdio host configuration for this interpreter, without session secrets."""
    from services.agent.connection import connection

    try:
        typer.echo(json.dumps({"ok": True, "result": connection(config)}, ensure_ascii=False))
    except PVIError as exc:
        typer.echo(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message}}))
        raise typer.Exit(1) from exc


def client(config=None):
    return AgentClient(load_agent_settings(config))


@app.command("doctor")
def doctor(
    config: Path | None = None,
    check_models: bool = False,
    require: str = typer.Option(
        "catalogue", help="catalogue/import/tagging/batch_tagging/tag_search/visual_search"
    ),
):
    """Read-only offline/online diagnosis. --check-models hashes active files; never inference."""
    if require not in {"catalogue", "import", "tagging", "batch_tagging", "tag_search", "visual_search"}:
        typer.echo(json.dumps({"ok": False, "error": {"code": "DIAGNOSTIC_TARGET_INVALID"}}))
        raise typer.Exit(1)
    try:
        report = client(config).diagnose(check_models)
    except PVIError as exc:
        typer.echo(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message}}))
        raise typer.Exit(1) from exc
    typer.echo(json.dumps({"ok": True, "result": report}, ensure_ascii=False))
    if report["state"] != "READY" or not report["backend"][require]["ready"]:
        raise typer.Exit(1)


@app.command("operations")
def operations():
    typer.echo(json.dumps(describe_operations(), ensure_ascii=False))


@app.command("tools")
def tools():
    """Discover typed request schemas (no running backend required)."""
    typer.echo(json.dumps(describe_tools(), ensure_ascii=False))


@app.command("tool")
def tool(name: str, input_file: Path = typer.Option(..., "--input"), config: Path | None = None):
    """Call one typed tool with the request JSON object; thumbnails return bounded base64."""
    try:
        if input_file.stat().st_size > 128 * 1024:
            raise PVIError("AGENT_INPUT_TOO_LARGE", "Input file exceeds 128KiB", 422)
        request = json.loads(input_file.read_text(encoding="utf-8"))
        result = AgentTools(client(config)).call(name, request)
        typer.echo(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except (PVIError, OSError, ValueError, TypeError) as exc:
        typer.echo(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": getattr(exc, "code", "AGENT_INPUT_INVALID"),
                        "message": exc.message
                        if isinstance(exc, PVIError)
                        else "Cannot read the request JSON",
                        "details": getattr(exc, "details", {}),
                    },
                },
                ensure_ascii=False,
            )
        )
        raise typer.Exit(1) from exc


@app.command("call")
def call(operation: str, input_file: Path = typer.Option(..., "--input"), config: Path | None = None):
    """Input JSON: body/path/query/operation_key. No token is passed on the command line."""
    try:
        if input_file.stat().st_size > 128 * 1024:
            raise PVIError("AGENT_INPUT_TOO_LARGE", "Input file exceeds 128KiB", 422)
        args = json.loads(input_file.read_text(encoding="utf-8"))
        if not isinstance(args, dict) or set(args) - {"body", "path", "query", "operation_key"}:
            raise PVIError("AGENT_INPUT_INVALID", "Expected body/path/query/operation_key object", 422)
        result = client(config).call(operation, **args)
        typer.echo(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except (PVIError, OSError, ValueError, TypeError) as exc:
        typer.echo(
            json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": getattr(exc, "code", "AGENT_INPUT_INVALID"),
                        "message": str(exc),
                        "details": getattr(exc, "details", {}),
                    },
                },
                ensure_ascii=False,
            )
        )
        raise typer.Exit(1) from exc


@app.command("mcp")
def mcp(config: Path | None = None, read_only: bool = False):
    """Serve MCP over stdio; stdout is reserved for protocol messages."""
    from services.agent.mcp_server import create_server

    create_server(client(config), read_only=read_only).run(transport="stdio")
