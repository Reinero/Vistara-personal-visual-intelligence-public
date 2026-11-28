"""Strict stored shape for v3 mixed catalog/tag album rules."""

from pydantic import ValidationError

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.kernel.tag_types import canonical, require
from pvi_core.kernel.types import PVIError
from pvi_core.taxonomy.multi_source_query import validate_scope


def validate_mixed_rule(value):
    code = "ALBUM_DEFINITION_UNSUPPORTED"
    required = {
        "version",
        "name",
        "query_schema_version",
        "label_scope",
        "prediction_scope",
        "filter_expression",
        "library_scope",
        "include_hidden",
        "sort",
        "browse_filters",
    }
    require(isinstance(value, dict) and set(value) == required, code, status=422)
    require(
        type(value["version"]) is int
        and value["version"] == 3
        and type(value["query_schema_version"]) is int
        and value["query_schema_version"] in {2, 3}
        and isinstance(value["name"], str)
        and 1 <= len(value["name"]) <= 100
        and isinstance(value["label_scope"], str)
        and value["label_scope"] in {"CONFIRMED", "EFFECTIVE", "PREDICTED"}
        and value["include_hidden"] is False,
        code,
        status=422,
    )
    scope = value["library_scope"]
    require(
        isinstance(scope, dict)
        and set(scope) == {"mode", "ids"}
        and isinstance(scope["mode"], str)
        and scope["mode"] in {"ALL_ENABLED", "FIXED_IDS"}
        and isinstance(scope["ids"], list)
        and all(isinstance(x, str) and x for x in scope["ids"])
        and len(scope["ids"]) <= 50
        and len(set(scope["ids"])) == len(scope["ids"])
        and bool(scope["ids"]) == (scope["mode"] == "FIXED_IDS"),
        code,
        status=422,
    )
    try:
        filters = BrowseFilters.model_validate(value["browse_filters"])
    except ValidationError as exc:
        raise PVIError(code, "基础查询规则无效", 422) from exc
    normalized = filters.model_dump(mode="json")
    require(
        canonical(normalized) == canonical(value["browse_filters"])
        and filters.library_ids == scope["ids"]
        and value["sort"] == filters.sort
        and (filters.directory is None or len(filters.library_ids) == 1),
        code,
        status=422,
    )
    expression = value["filter_expression"]
    require(
        isinstance(expression, dict)
        and set(expression) == {"ast_version", "tag_source", "root"}
        and type(expression["ast_version"]) is int
        and expression["ast_version"] == 1,
        code,
        status=422,
    )
    validate_scope(value["query_schema_version"], value["label_scope"], value["prediction_scope"])
    if expression["root"] is None:
        require(expression["tag_source"] is None, code, status=422)
    return filters


def base_only(value):
    return (
        isinstance(value, dict)
        and value.get("version") == 3
        and isinstance(value.get("filter_expression"), dict)
        and value["filter_expression"].get("root") is None
    )
