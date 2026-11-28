"""Versioned Boolean syntax, strict AST validation, and strong Kleene evaluation."""

import json
import re
import unicodedata

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError

FIELDS = {"canonical", "tag", "raw_tag", "character", "copyright", "artist", "source", "tag_source", "user"}
TOKEN = re.compile(
    r'\s*(?:(?P<op>AND\b|OR\b|NOT\b)|(?P<punct>[()])|(?P<pred>[a-zA-Z_]+:(?:"(?:[^"\\]|\\.)*"|[^\s():"]+)))',
    re.I,
)


def parse(text):
    require(isinstance(text, str) and len(text) <= 4096, "QUERY_TOO_COMPLEX", status=400)
    if not text.strip():
        return {"ast_version": 1, "tag_source": None, "root": None}
    tokens = []
    pos = 0
    while pos < len(text.rstrip()):
        m = TOKEN.match(text, pos)
        if not m:
            raise PVIError("QUERY_SYNTAX", "条件语法错误", 400, span=[pos, pos + 1])
        tokens.append((m.lastgroup, m.group(m.lastgroup), m.start(m.lastgroup)))
        pos = m.end()
    cursor = 0

    def expression(level=0, minimum=0):
        nonlocal cursor
        require(level <= 16, "QUERY_TOO_COMPLEX", status=400)
        if cursor >= len(tokens):
            raise PVIError("QUERY_SYNTAX", "条件不完整", 400, span=[len(text), len(text)])
        kind, value, start = tokens[cursor]
        cursor += 1
        if kind == "op" and value.upper() == "NOT":
            node = {"kind": "not", "child": expression(level + 1, 3)}
        elif value == "(":
            node = expression(level + 1)
            require(cursor < len(tokens) and tokens[cursor][1] == ")", "QUERY_SYNTAX", status=400)
            cursor += 1
        elif kind == "pred":
            field, raw = value.split(":", 1)
            try:
                val = json.loads(raw) if raw.startswith('"') else raw
            except ValueError as e:
                raise PVIError("QUERY_SYNTAX", "引号转义无效", 400, span=[start, start + len(value)]) from e
            node = {"kind": "predicate", "field": field.lower(), "value": val}
        else:
            raise PVIError("QUERY_SYNTAX", "需要标签条件", 400, span=[start, start + len(value)])
        while cursor < len(tokens):
            k, v, _ = tokens[cursor]
            op = v.upper()
            prec = {"OR": 1, "AND": 2}.get(op, 0)
            if k != "op" or not prec or prec < minimum:
                break
            cursor += 1
            right = expression(level, prec + 1)
            node = {
                "kind": "group",
                "op": op,
                "children": [
                    *(node["children"] if node.get("kind") == "group" and node.get("op") == op else [node]),
                    right,
                ],
            }
        return node

    root = expression()
    require(cursor == len(tokens), "QUERY_SYNTAX", status=400)

    # Only a positive top-level AND scope may be extracted.
    def conjuncts(node):
        if node.get("kind") == "group" and node.get("op") == "AND":
            return [part for c in node["children"] for part in conjuncts(c)]
        return [node]

    parts = conjuncts(root)
    scopes = [n for n in parts if n.get("field") == "tag_source"]
    require(len(scopes) <= 1, "QUERY_SCOPE_INVALID", status=400)
    scope = scopes[0]["value"] if scopes else None
    rest = [n for n in parts if n not in scopes]
    if scopes:
        root = rest[0] if len(rest) == 1 else {"kind": "group", "op": "AND", "children": rest}
    return {"ast_version": 1, "tag_source": scope, "root": root}


def serialize(expr):
    def node(n):
        if n["kind"] == "predicate":
            value = n["value"]
            value = (
                json.dumps(value, ensure_ascii=False)
                if not value or re.search(r'[\s():"\\]', value)
                else value
            )
            return n["field"] + ":" + value
        if n["kind"] == "not":
            return "NOT (" + node(n["child"]) + ")"
        return "(" + (" " + n["op"] + " ").join(node(c) for c in n["children"]) + ")"

    result = node(expr["root"]) if expr["root"] else ""
    return (
        "tag_source:" + json.dumps(expr["tag_source"], ensure_ascii=False) + " AND (" + result + ")"
        if expr["tag_source"]
        else result
    )


def normalize(expr, concepts):
    resolved, refs, _ = normalize_with_alias_context(expr, concepts)
    return resolved, refs


def normalize_with_alias_context(expr, concepts, raw_names=None):
    require(
        isinstance(expr, dict)
        and set(expr) == {"ast_version", "tag_source", "root"}
        and type(expr["ast_version"]) is int
        and expr["ast_version"] == 1,
        "QUERY_SCHEMA_UNSUPPORTED",
        status=400,
    )
    require(
        expr["tag_source"] is None or isinstance(expr["tag_source"], str), "QUERY_SCOPE_INVALID", status=400
    )
    if expr["tag_source"] is not None:
        raise PVIError("CAPABILITY_UNAVAILABLE", "M2-B未交付provider证据查询", 503)
    count = 0
    refs = []
    uses_aliases = False

    def resolve(n, depth=0, path="root"):
        try:
            return resolve_node(n, depth, path)
        except PVIError as e:
            e.details.setdefault("node_path", path)
            raise

    def resolve_node(n, depth=0, path="root"):
        nonlocal count, uses_aliases
        require(isinstance(n, dict), "QUERY_SYNTAX", status=400)
        kind = n.get("kind")
        if kind == "predicate":
            count += 1
            require(count <= 128, "QUERY_TOO_COMPLEX", status=400)
            require(
                set(n) == {"kind", "field", "value"}
                and isinstance(n["field"], str)
                and n["field"] in FIELDS - {"tag_source"}
                and isinstance(n["value"], str),
                "QUERY_SYNTAX",
                status=400,
            )
            field = n["field"]
            value = unicodedata.normalize("NFC", n["value"])
            if field == "source":
                raise PVIError("CAPABILITY_UNAVAILABLE", "M2-B未交付provider证据查询", 503)
            if field in {"canonical", "tag", "character", "copyright", "artist"}:
                uses_aliases |= field != "canonical"
                matches = [
                    c
                    for c in concepts
                    if (
                        c["slug"] == value
                        if field == "canonical"
                        else value in [c["slug"], c["display_name"], *c["aliases"]]
                    )
                    and (field not in {"character", "copyright", "artist"} or c["type"] == field)
                ]
                if field == "tag" and raw_names and value in raw_names:
                    require(
                        not matches, "AMBIGUOUS_ALIAS", "名称同时对应概念与原词，请选择具体原词。", status=400
                    )
                    return {"kind": "predicate", "field": "raw_tag", "value": raw_names[value]}
                require(matches, "UNKNOWN_CONCEPT", status=400)
                if len(matches) > 1:
                    raise PVIError(
                        "AMBIGUOUS_ALIAS", "请选择明确概念", 400, candidates=[c["slug"] for c in matches]
                    )
                value = matches[0]["slug"]
                refs.append(matches[0]["concept_id"])
                if field == "tag":
                    field = "canonical"
            return {"kind": "predicate", "field": field, "value": value}
        require(depth < 16, "QUERY_TOO_COMPLEX", status=400)
        if kind == "not":
            require(set(n) == {"kind", "child"}, "QUERY_SYNTAX", status=400)
            return {"kind": "not", "child": resolve(n["child"], depth + 1, path + "/child")}
        require(
            kind == "group"
            and set(n) == {"kind", "op", "children"}
            and isinstance(n["op"], str)
            and n["op"] in {"AND", "OR"}
            and isinstance(n["children"], list)
            and len(n["children"]) >= 1,
            "QUERY_SYNTAX",
            status=400,
        )
        children = [resolve(c, depth + 1, path + "/children/" + str(i)) for i, c in enumerate(n["children"])]
        return children[0] if len(children) == 1 else {"kind": "group", "op": n["op"], "children": children}

    value = {
        "ast_version": 1,
        "tag_source": None,
        "root": resolve(expr["root"]) if expr["root"] is not None else None,
    }
    require(len(serialize(value)) <= 4096, "QUERY_TOO_COMPLEX", status=400)
    return value, refs, uses_aliases


def evaluate(node, predicate):
    if node is None:
        return True
    if node["kind"] == "predicate":
        return predicate(node["field"], node["value"])
    if node["kind"] == "not":
        v = evaluate(node["child"], predicate)
        return None if v is None else not v
    values = [evaluate(n, predicate) for n in node["children"]]
    if node["op"] == "AND":
        return False if False in values else None if None in values else True
    return True if True in values else None if None in values else False
