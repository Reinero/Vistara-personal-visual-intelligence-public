"""Common catalogue and alias operations without hand-writing JSON files."""

import json
from pathlib import Path

import typer

from pvi_core.kernel.types import PVIError
from services.agent.client import AgentClient
from services.agent.diagnostics import load_agent_settings

app = typer.Typer(help="Browse published model vocabulary and maintain exact user aliases.")


def run(config, operation, **kwargs):
    try:
        result = AgentClient(load_agent_settings(config)).call(operation, **kwargs)
        typer.echo(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except PVIError as exc:
        typer.echo(
            json.dumps(
                {"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}},
                ensure_ascii=False,
            )
        )
        raise typer.Exit(1) from exc


@app.command()
def labels(
    fingerprint: str,
    config: Path = typer.Option(...),
    q: str | None = None,
    exact: bool = False,
    category: str | None = None,
    mapped: bool | None = None,
    include_hits: bool = False,
    sort: str = "manifest",
    cursor: str | None = None,
    limit: int = 50,
):
    """Read one manifest page; use its next_cursor with unchanged options."""
    query = {
        "q": q,
        "exact": exact,
        "category": category,
        "mapped": mapped,
        "include_hits": include_hits,
        "sort": sort,
        "cursor": cursor,
        "limit": limit,
    }
    run(
        config,
        "model_label_catalogue",
        path={"fingerprint": fingerprint},
        query={key: value for key, value in query.items() if value is not None},
    )


@app.command()
def models(config: Path = typer.Option(...)):
    """Discover registered model fingerprints for the labels command."""
    run(config, "predictors")


@app.command()
def resolve(alias: str, config: Path = typer.Option(...)):
    """Resolve an exact concept name or alias with its origin and current revisions."""
    run(config, "resolve_tag_name", query={"alias": alias})


@app.command()
def search(
    name: str,
    config: Path = typer.Option(...),
    raw: bool = False,
    source_id: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
):
    """Search published tags by exact name/alias, or use --raw for model vocabulary."""
    field = "raw_tag" if raw else "tag"
    run(
        config,
        "search",
        body={
            "filters": {},
            "filter_query": f"{field}:{json.dumps(name, ensure_ascii=False)}",
            "label_scope": "EFFECTIVE",
            "query_schema_version": 3,
            "cursor": cursor,
            "limit": limit,
            "prediction_scope": {
                "selection": "FIXED_SOURCES" if source_id else "ALL_ACTIVE",
                "source_ids": [source_id] if source_id else [],
                "support": "ANY",
            },
        },
    )


@app.command()
def preview(alias: str, concept_id: str, config: Path = typer.Option(...)):
    """Preview a proposed alias without saving it."""
    run(config, "preview_tag_alias", body={"alias": alias, "concept_id": concept_id})


@app.command()
def add(
    alias: str,
    concept_id: str,
    expected_revision: int = typer.Option(...),
    expected_taxonomy_revision: int = typer.Option(...),
    operation_key: str = typer.Option(...),
    config: Path = typer.Option(...),
):
    """Explicitly save one user alias at the previewed revisions."""
    run(
        config,
        "add_tag_alias",
        operation_key=operation_key,
        body={
            "alias": alias,
            "concept_id": concept_id,
            "expected_revision": expected_revision,
            "expected_taxonomy_revision": expected_taxonomy_revision,
        },
    )


@app.command()
def retract(
    alias_id: str,
    expected_revision: int = typer.Option(...),
    expected_taxonomy_revision: int = typer.Option(...),
    operation_key: str = typer.Option(...),
    config: Path = typer.Option(...),
):
    """Retract the exact user record (use alias_id from the saved receipt)."""
    run(
        config,
        "retract_tag_alias",
        path={"alias_id": alias_id},
        operation_key=operation_key,
        body={
            "expected_revision": expected_revision,
            "expected_taxonomy_revision": expected_taxonomy_revision,
        },
    )
