import unicodedata
from typing import Literal

from fastapi import Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, StrictInt, StrictStr, model_validator

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.taxonomy.query_language import FIELDS
from pvi_core.workflows.model_label_catalogue import label_catalogue
from services.api.tagging import Scope, page


class Concept(StrictModel):
    canonical_name: str = Field(min_length=1, max_length=128)
    slug: str | None = None
    type: Literal["general", "character", "copyright", "artist", "style", "meta"] = "general"
    aliases: list[str] = Field(default_factory=list, max_length=100)


class AliasPreview(StrictModel):
    alias: str = Field(min_length=1, max_length=512)
    concept_id: str = Field(min_length=1, max_length=128)


class AliasRevision(StrictModel):
    expected_revision: StrictInt = Field(ge=0)
    expected_taxonomy_revision: StrictInt = Field(ge=0)


class AliasAdd(AliasPreview, AliasRevision):
    pass


class Vocabulary(StrictModel):
    format_version: Literal[1] = 1
    version: str = Field(min_length=1, max_length=128)
    namespace: str = Field(min_length=1, max_length=128)
    label_manifest_hash: str = Field(pattern="^[a-f0-9]{64}$")
    mappings: dict[str, str]


class Correction(StrictModel):
    asset_id: str
    target_key: dict[str, str]
    action: Literal["ADD_CONFIRMED", "SUPPRESS_PREDICTION", "RETRACT"]
    expected_target_revision: int = Field(ge=0)
    target_event_id: str | None = None
    reason: str = Field(default="", max_length=2000)


class ReviewFeedbackBody(StrictModel):
    review_context_version: int = Field(default=1, ge=1, le=2, strict=True)
    source_ids: list[str] | None = None
    source_set_id: str | None = None
    asset_id: str
    profile_ids: list[str] = Field(min_length=1, max_length=2)
    kind: Literal["MISSING_TAG", "USABILITY"]
    message: str = Field(min_length=1, max_length=2000)


class ReviewRetract(StrictModel):
    expected_revision: int = Field(ge=1)


class SourceCorrection(Correction):
    expected_target_revision: int = Field(ge=0, strict=True)
    event_format_version: int = Field(ge=2, le=2, strict=True)
    scope: Literal["SOURCE", "GLOBAL"]
    model_source_id: str | None = None
    context_kind: Literal["DRAFT", "PUBLISHED"] | None = None
    expected_profile_id: str | None = None
    expected_source_set_id: str | None = None


class Batch(StrictModel):
    items: list[Correction] = Field(min_length=1, max_length=200)


class Activation(StrictModel):
    expected_activation_revision: int = Field(ge=0)
    selection_id: str
    confirm_partial: bool = False


class Empty(StrictModel):
    pass


class ConfirmedContext(StrictModel):
    store_id: StrictStr = Field(min_length=1)
    catalog_revision: StrictInt = Field(ge=0)
    taxonomy_revision: StrictInt = Field(ge=0)
    source_registry_revision: StrictInt = Field(ge=0)
    activation_revision: StrictInt = Field(ge=0)
    capability_revision: StrictInt = Field(ge=0)
    active_source_set_id: StrictStr | None
    legacy_profile_id: StrictStr | None
    expected_projection_id: StrictStr | None


class ConfirmedPreparation(StrictModel):
    initialization_schema_version: StrictInt = Field(ge=1, le=1)
    mode: Literal["CONFIRMED_ONLY"]
    expected_context: ConfirmedContext
    context_checksum: StrictStr = Field(pattern="^[0-9a-f]{64}$")


class SettingsBody(StrictModel):
    expected_active_source_set_id: str | None = None
    expected_revision: int = Field(ge=0)
    expected_active_profile_id: str | None
    library_scope: Scope
    auto_process_new: bool


class Context(StrictModel):
    library_ids: list[str] = Field(default_factory=list)
    include_hidden: bool = False
    sort: Literal["imported_desc", "imported_asc"] = "imported_desc"


class Normalize(StrictModel):
    target: Literal["filter_query", "tag_query"] = "filter_query"
    text: str | None = Field(default=None, max_length=4096)
    expression: dict | None = None
    query_schema_version: int = Field(default=1, strict=True)
    label_scope: Literal["CONFIRMED", "EFFECTIVE", "PREDICTED"] | None = None
    prediction_scope: dict | None = None
    expected_taxonomy_revision: int | None = None

    @model_validator(mode="after")
    def valid(self):
        if (self.text is None) == (self.expression is None):
            raise ValueError("choose text or expression")
        return self


class Preview(Normalize):
    context: Context = Field(default_factory=Context)
    expected_catalog_revision: int | None = None


class Suggest(StrictModel):
    target: Literal["filter_query", "tag_query"] = "filter_query"
    field: str = "canonical"
    q: str = Field(default="", max_length=512)
    context: Context = Field(default_factory=Context)
    scope: Literal["current_library", "all_known"] = "current_library"
    tag_source: str | None = None
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=200)
    query_schema_version: int = Field(default=1, strict=True)
    label_scope: Literal["CONFIRMED", "EFFECTIVE", "PREDICTED"] | None = None
    prediction_scope: dict | None = None
    count_mode: Literal["EXACT", "LABEL_ONLY"] = "EXACT"


class TagSearch(StrictModel):
    tag_query: str | None = Field(default=None, max_length=4096)
    filter_query: str | None = Field(default=None, max_length=4096)
    query_schema_version: int = Field(default=1, strict=True)
    label_scope: Literal["CONFIRMED", "EFFECTIVE", "PREDICTED"] | None = None
    prediction_scope: dict | None = None
    library_ids: list[str] = Field(default_factory=list)
    include_hidden: bool = False
    sort: Literal["imported_desc", "imported_asc"] = "imported_desc"
    cursor: str | None = None
    top_k: int = Field(default=20, ge=1, le=100)
    expected_taxonomy_revision: int | None = None
    expected_catalog_revision: int | None = None


def register_tag_governance(app, c, mutate):
    g, w = c.tag_governance, c.tag_projection

    def write(request, fn, status=200):
        def action(tx):
            g.available()
            return status, fn(tx)

        scoped = (
            request.url.path == "/api/tags/corrections/v2"
            or request.state.payload.get("review_context_version") == 2
        )
        return mutate(request, action, authorize=None if scoped else lambda tx: g.available())

    def state(tx):
        return g.projection_status(tx)

    @app.get("/api/tags/projection-state")
    def projection_state():
        g.available()
        with c.store.read() as tx:
            return state(tx)

    @app.get("/api/assets/{aid}/tag-review")
    def review_candidates(
        aid: str, profile_id: list[str] = Query(...), review_context_version: int = Query(1, ge=1, le=2)
    ):
        with c.store.read() as tx:
            return c.tag_review.candidates(tx, aid, profile_id, review_context_version)

    @app.get("/api/tags/review-feedback")
    def review_feedback(asset_id: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            c.assets.detail(tx, asset_id)
            return page(c.tag_review.feedback.list(tx, asset_id), cursor, limit)

    @app.post("/api/tags/review-feedback")
    def create_review_feedback(body: ReviewFeedbackBody, request: Request):
        return write(request, lambda tx: c.tag_review.create_feedback(tx, body.model_dump()), 201)

    @app.post("/api/tags/review-feedback/{fid}/retract")
    def retract_review_feedback(fid: str, body: ReviewRetract, request: Request):
        return write(request, lambda tx: c.tag_review.feedback.retract(tx, fid, body.expected_revision))

    @app.get("/api/tags/concepts")
    def concepts(cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return page(g.concepts(tx), cursor, limit)

    @app.post("/api/tags/concepts")
    def create(body: Concept, request: Request):
        def action(tx):
            result = g.create_concept(tx, body.model_dump())
            return result | {"rebuild": w.after_facts(tx) if g.active(tx)["projection_id"] else None}

        return write(request, action, 201)

    @app.get("/api/tags/user-aliases")
    def user_aliases(
        concept_id: str | None = None,
        history: bool = False,
        cursor: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ):
        with c.store.read() as tx:
            aliases = g.user_aliases
            return aliases.context(tx) | page(aliases.rows(tx, concept_id, history=history), cursor, limit)

    from sqlalchemy import text as sql

    class CandidateNames(StrictModel):
        expected_revision: int = Field(ge=0, strict=True)
        names: list[str] = Field(max_length=24)

    def candidate_state(tx, fp, label):
        import json

        from pvi_core.kernel.tag_types import require

        manifest = c.taggers.manifest(tx, fp)
        require(any(str(row["label_id"]) == label for row in manifest["label_data"]), "NOT_FOUND", status=404)
        key = "catalogue_candidate_" + fp + ":" + label
        raw = tx.connection.execute(sql("SELECT value FROM app_state WHERE name=:key"), {"key": key}).scalar()
        return key, json.loads(raw) if raw else {"revision": 0, "names": []}

    @app.get("/api/tags/predictors/{fp}/candidate-names/{label}")
    def candidate_names(fp: str, label: str):
        with c.store.read() as tx:
            return candidate_state(tx, fp, label)[1] | {"mapping": mapping_state(tx, fp, label)[1]}

    def mapping_state(tx, fp, label):
        import json

        key = "catalogue_mapping_" + fp + ":" + label
        value = tx.connection.execute(
            sql("SELECT value FROM app_state WHERE name=:key"), {"key": key}
        ).scalar()
        return key, json.loads(value) if value else {"revision": 0, "name": None}

    class RawMapping(StrictModel):
        expected_revision: int = Field(ge=0, strict=True)
        name: str | None = Field(max_length=128)

    @app.post("/api/tags/predictors/{fp}/confirmed-name/{label}")
    def set_raw_mapping(fp: str, label: str, body: RawMapping, request: Request):
        import json

        def save(tx):
            manifest = c.taggers.manifest(tx, fp)
            row = next((r for r in manifest["label_data"] if str(r["label_id"]) == label), None)
            require(row is not None, "NOT_FOUND", status=404)
            key, old = mapping_state(tx, fp, label)
            require(old["revision"] == body.expected_revision, "REVISION_CONFLICT", "词条已变化，请刷新。")
            name = body.name
            if name is not None:
                name = g.user_aliases.normalized(name.strip())
                match = g.user_aliases.resolve(tx, name)
                require(
                    match["status"] == "UNREGISTERED"
                    or (match["status"] == "RAW_RESOLVED" and match["raw_targets"] == [row["name"]]),
                    "ALIAS_CONFLICT",
                    "名称已对应其他查询目标。",
                )
                require(
                    not any(
                        name == item["name"]
                        for model in c.taggers.models(tx)
                        for item in c.taggers.manifest(tx, model["fingerprint"])["label_data"]
                    ),
                    "ALIAS_CONFLICT",
                    "名称与模型原词相同。",
                )
            if name == old["name"]:
                return old
            value = {
                "revision": old["revision"] + 1,
                "name": name,
                "raw_tag": row["name"],
                "fingerprint": fp,
                "label_id": label,
            }
            tx.connection.execute(
                sql(
                    "INSERT INTO app_state(name,value) VALUES(:key,:value) ON CONFLICT(name) DO UPDATE SET value=excluded.value"
                ),
                {"key": key, "value": json.dumps(value, ensure_ascii=False)},
            )
            c.store.bump(tx, "tag_aliases")
            c.store.audit(tx, "tags.raw_mapping", key, {"revision": value["revision"]})
            return value

        return write(request, save)

    @app.post("/api/tags/predictors/{fp}/candidate-names/{label}")
    def save_names(fp: str, label: str, body: CandidateNames, request: Request):
        import json

        from pvi_core.kernel.tag_types import require

        def save(tx):
            key, old = candidate_state(tx, fp, label)
            require(old["revision"] == body.expected_revision, "REVISION_CONFLICT")
            names = list(dict.fromkeys(name.strip() for name in body.names))
            require(all(0 < len(n) <= 128 for n in names), "INVALID_NAME", status=422)
            value = {"revision": old["revision"] + 1, "names": names}
            c.store.bump(tx, "tag_aliases")
            tx.connection.execute(
                sql(
                    "INSERT INTO app_state(name,value) VALUES(:key,:value) ON CONFLICT(name) DO UPDATE SET value=excluded.value"
                ),
                {"key": key, "value": json.dumps(value, ensure_ascii=False)},
            )
            return value

        return write(request, save)

    @app.get("/api/tags/resolve-name")
    def resolve_name(alias: str = Query(min_length=1, max_length=512)):
        with c.store.read() as tx:
            return g.user_aliases.resolve(tx, alias)

    @app.post("/api/tags/user-aliases/preview")
    def preview_alias(body: AliasPreview):
        with c.store.read() as tx:
            return g.user_aliases.preview(tx, body.alias, body.concept_id)

    @app.post("/api/tags/user-aliases")
    def add_alias(body: AliasAdd, request: Request):
        return write(request, lambda tx: g.user_aliases.add(tx, body.model_dump()), 201)

    @app.post("/api/tags/user-aliases/{alias_id}/retract")
    def retract_alias(alias_id: str, body: AliasRevision, request: Request):
        return write(request, lambda tx: g.user_aliases.retract(tx, alias_id, body.model_dump()))

    @app.post("/api/tags/vocabularies")
    def vocabulary(body: Vocabulary, request: Request):
        return write(request, lambda tx: c.tags.register_vocabulary_data(tx, body.model_dump()), 201)

    @app.get("/api/tags/predictors/{fp}/labels")
    def labels(fp: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        g.available()
        with c.store.read() as tx:
            return page(c.taggers.manifest(tx, fp)["label_data"], cursor, limit)

    @app.get("/api/tags/predictors/{fp}/catalogue")
    def model_label_catalogue(
        fp: str,
        q: str | None = Query(None, max_length=512),
        exact: bool = False,
        match_names: bool = False,
        category: str | None = Query(None, max_length=512),
        mapped: bool | None = None,
        include_hits: bool = False,
        sort: Literal["manifest", "hits"] = "manifest",
        cursor: str | None = Query(None, max_length=128),
        limit: int = Query(50, ge=1, le=200),
    ):
        with c.store.read() as tx:
            return label_catalogue(
                c,
                tx,
                fp,
                {
                    "q": q,
                    "exact": exact,
                    **({"match_names": True} if match_names else {}),
                    "category": category,
                    "mapped": mapped,
                    "include_hits": include_hits,
                    "sort": sort,
                },
                cursor,
                limit,
            )

    @app.post("/api/tags/corrections")
    def correct(body: Correction, request: Request):
        return write(request, lambda tx: w.correct(tx, body.model_dump()))

    @app.post("/api/tags/corrections/batch")
    def batch(body: Batch, request: Request):
        return write(request, lambda tx: w.batch(tx, [v.model_dump() for v in body.items]))

    @app.post("/api/tags/corrections/v2")
    def source_correct(body: SourceCorrection, request: Request):
        return write(request, lambda tx: w.correct_source(tx, body.model_dump()))

    @app.get("/api/tags/corrections/v2")
    def source_history(asset_id: str, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            c.assets.detail(tx, asset_id)
            return g.source_corrections.history(tx, asset_id, cursor, limit)

    @app.get("/api/tags/corrections")
    def history(asset_id: str | None = None, cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            if asset_id:
                c.assets.detail(tx, asset_id)
            rows = [
                {**r, "target_key": __import__("json").loads(r["target_key"])}
                for r in g.history(tx, asset_id)
            ]
            return page(rows, cursor, limit)

    @app.post("/api/tags/prediction-profiles/{pid}/activate")
    def activate(pid: str, body: Activation, request: Request):
        return write(request, lambda tx: w.activate(tx, pid, body.model_dump()), 202)

    from pvi_core.workflows.confirmed_initialization import ConfirmedInitialization

    initialization = ConfirmedInitialization(c.source_sets)

    @app.get("/api/tags/projections/readiness")
    def readiness(build_id: str | None = None):
        with c.store.read() as tx:
            return initialization.readiness(tx, build_id)

    @app.post("/api/tags/projections/rebuild")
    def rebuild(body: Empty | ConfirmedPreparation, request: Request):
        if isinstance(body, Empty):
            def replay():
                return c.store.replay(request.method, request.url.path, request.headers.get("idempotency-key", ""),
                                      request.state.payload, authorize=lambda tx: g.available())

            if receipt := replay():
                return JSONResponse(receipt[1], status_code=receipt[0])
            try:
                prepared = c.source_sets.prepare_rebuild()
            except PVIError:
                if receipt := replay():
                    return JSONResponse(receipt[1], status_code=receipt[0])
                raise
            return write(request, lambda tx: c.source_sets.accept_activation(tx, prepared), 202)
        return mutate(
            request,
            lambda tx: initialization.prepare(tx, body.model_dump()),
            authorize=lambda tx: g.available(),
        )

    @app.post("/api/tags/prediction-settings")
    def settings(body: SettingsBody, request: Request):
        return write(request, lambda tx: w.settings(tx, body.model_dump()))

    @app.get("/api/query/schema")
    def schema():
        return {
            "schema_version": 3,
            "ast_version": 1,
            "supported_query_schema_versions": [1, 2, 3],
            "label_scopes": ["CONFIRMED", "EFFECTIVE", "PREDICTED"],
            "operators": ["AND", "OR", "NOT"],
            "limits": {"predicates": 128, "depth": 16, "text": 4096},
            "fields": [
                {
                    "field_id": f,
                    "available": c.tags.enabled and f not in {"source", "tag_source"},
                    "reason_code": None
                    if c.tags.enabled and f not in {"source", "tag_source"}
                    else "CAPABILITY_UNAVAILABLE",
                }
                for f in sorted(FIELDS)
            ],
        }

    @app.post("/api/query/normalize")
    def normalize(body: Normalize):
        scope = g.mode(body.query_schema_version, body.label_scope)
        with c.store.read() as tx:
            if body.expected_taxonomy_revision is not None:
                require(
                    body.expected_taxonomy_revision == c.store.revision(tx, "taxonomy"),
                    "QUERY_CONTEXT_CHANGED",
                )
            result = g.normalize(tx, body.text, body.expression)
            _, _, meta = w.resolve_scope(
                tx,
                body.query_schema_version,
                scope,
                body.prediction_scope,
                w.uses_model(result["expression"]["root"]),
            )
            return result | {**meta, "query_schema_version": body.query_schema_version, "label_scope": scope}

    @app.post("/api/query/preview")
    def preview(body: Preview):
        import time

        with c.store.read() as tx:
            try:
                result = w.query(
                    tx,
                    body.text,
                    body.context.model_dump(),
                    body.query_schema_version,
                    body.label_scope,
                    limit=1,
                    expected_taxonomy=body.expected_taxonomy_revision,
                    expected_catalog=body.expected_catalog_revision,
                    expression=body.expression,
                    deadline=time.monotonic() + 2,
                    prediction_scope=body.prediction_scope,
                )
                c.evaluation_workflows.record_development_searches([body.text, result["canonical_text"]])
                with c.store.read() as current_tx:
                    w.verify_result(current_tx, result)
                return {k: v for k, v in result.items() if k not in {"items", "next_cursor"}} | {
                    "count_status": "EXACT"
                }
            except PVIError as e:
                if e.code != "COUNT_BUDGET_EXCEEDED":
                    raise
                normalized = g.normalize(tx, body.text, body.expression)
                _, _, meta = w.resolve_scope(
                    tx,
                    body.query_schema_version,
                    g.mode(body.query_schema_version, body.label_scope),
                    body.prediction_scope,
                    w.uses_model(normalized["expression"]["root"]),
                )
                return normalized | {
                    **meta,
                    "count": None,
                    "unknown_count": None,
                    "count_status": "UNAVAILABLE",
                    "reason_code": e.code,
                    "query_schema_version": body.query_schema_version,
                    "label_scope": g.mode(body.query_schema_version, body.label_scope),
                    "catalog_revision": c.store.revision(tx),
                }

    @app.post("/api/query/suggestions")
    def suggestions(body: Suggest):
        import time

        started = time.monotonic()
        g.available()
        scope = g.mode(body.query_schema_version, body.label_scope)
        require(body.field in FIELDS, "QUERY_SYNTAX", status=400)
        require(
            body.tag_source is None and body.field not in {"source", "tag_source"},
            "CAPABILITY_UNAVAILABLE",
            status=503,
        )
        with c.store.read() as tx:
            projection, data, meta = w.query_data(
                tx, body.query_schema_version, scope, body.prediction_scope, body.field != "user"
            )
            require(
                not (
                    body.query_schema_version != 3
                    and scope == "EFFECTIVE"
                    and data.get("multi_source")
                    and body.field != "user"
                ),
                "SOURCE_SET_UPGRADE_REQUIRED",
            )
            base = w.query(
                tx,
                "",
                body.context.model_dump(),
                body.query_schema_version,
                scope,
                limit=100000,
                expected_taxonomy=projection["taxonomy_revision"],
                deadline=started + 2,
                explanations=False,
                prediction_scope=body.prediction_scope,
            )
            allowed = base["items"]
            match_context = g.match_context(data)
            counts = None
            if body.query_schema_version == 3 and body.field != "user":
                from pvi_core.taxonomy.candidate_counts import CandidateCounts

                counts = CandidateCounts(data, allowed, started + 2)
            items = []
            if body.field == "raw_tag":
                candidates = [
                    {"value": v, "label": v, "id": "raw:" + v}
                    for v in sorted(
                        {
                            unicodedata.normalize("NFC", label["name"])
                            for source in (
                                [data] if body.query_schema_version != 3 else data["source_views"].values()
                            )
                            for label in source["labels"]
                        }
                    )
                ]
            elif body.field == "user":
                candidates = [{"value": "hidden", "label": "隐藏", "id": "user:hidden"}]
            else:
                candidates = [
                    {
                        "value": v["slug"],
                        "label": v["display_name"],
                        "id": v["concept_id"],
                        "aliases": v["aliases"],
                    }
                    for v in g.concepts(tx)
                    if body.field not in {"character", "copyright", "artist"} or v["type"] == body.field
                ]
            for value in candidates:
                if (
                    body.q.casefold()
                    not in " ".join([value["label"], value["value"], *value.get("aliases", [])]).casefold()
                ):
                    continue
                require(time.monotonic() - started < 2, "CANDIDATE_QUERY_BUDGET_EXCEEDED")
                expr = {
                    "ast_version": 1,
                    "tag_source": None,
                    "root": {"kind": "predicate", "field": body.field, "value": value["value"]},
                }
                expr["root"]["value"] = unicodedata.normalize("NFC", value["value"])
                if body.field == "tag":
                    expr["root"]["field"] = "canonical"
                exact = counts.count(expr["root"]["field"], expr["root"]["value"], scope) if counts else None
                if body.count_mode == "LABEL_ONLY":
                    exists = (
                        body.scope == "all_known"
                        or any(g.match(data, a, expr, scope, match_context) is True for a in allowed)
                        if exact is None
                        else body.scope == "all_known" or exact[0] > 0
                    )
                    if not exists:
                        continue
                    count = confirmed = unknown = None
                else:
                    truth = (
                        [g.match(data, a, expr, scope, match_context) for a in allowed]
                        if exact is None
                        else []
                    )
                    count = exact[0] if exact else sum(t is True for t in truth)
                    unknown = exact[2] if exact else sum(t is None for t in truth)
                    if body.scope == "current_library" and not count:
                        continue
                    confirmed = (
                        exact[1]
                        if exact is not None
                        else sum(g.match(data, a, expr, "CONFIRMED", match_context) is True for a in allowed)
                        if scope == "EFFECTIVE"
                        else 0
                        if scope == "PREDICTED"
                        else count
                    )
                require(time.monotonic() - started < 2, "CANDIDATE_QUERY_BUDGET_EXCEEDED")
                items.append(
                    {
                        "candidate_id": value["id"],
                        "field": expr["root"]["field"],
                        "display_label": value["label"],
                        "canonical_value": value["value"],
                        "match_count": count,
                        "confirmed_count": confirmed if body.count_mode == "EXACT" else None,
                        "predicted_only_count": count - confirmed if body.count_mode == "EXACT" else None,
                        "unknown_count": unknown,
                        "selectable": True,
                        "insertion_predicate": expr["root"],
                    }
                )
            items.sort(
                key=lambda r: (
                    (0 if r["display_label"].casefold() == body.q.casefold() else 1),
                    -(r["match_count"] or 0),
                    r["canonical_value"],
                    r["candidate_id"],
                )
            )
            require(
                c.store.revision(tx, "taxonomy") == projection["taxonomy_revision"]
                and c.store.revision(tx) == base["catalog_revision"],
                "QUERY_CONTEXT_CHANGED",
            )
            signature = [
                body.model_dump(exclude={"cursor", "limit"}),
                projection["projection_id"],
                c.store.revision(tx),
                c.store.revision(tx, "capability"),
                meta,
            ]
            # Context-bound cursor even if counts coincidentally remain equal.
            from pvi_core.kernel.tag_types import checksum

            token = checksum(signature)
            cursor = None
            if body.cursor:
                require(body.cursor.startswith(token + "~"), "CURSOR_STALE")
                cursor = body.cursor.split("~", 1)[1]
            response = page(items, cursor, body.limit)
            if response["next_cursor"]:
                response["next_cursor"] = token + "~" + response["next_cursor"]
            with c.store.read() as current_tx:
                w.verify_result(current_tx, base)
            return response | {
                **meta,
                "count_mode": body.count_mode,
                "projection_version": projection["projection_id"],
                "catalog_revision": c.store.revision(tx),
                "taxonomy_revision": c.store.revision(tx, "taxonomy"),
                "query_schema_version": body.query_schema_version,
                "label_scope": scope,
                "count_basis": "scope_atom",
            }

    @app.post("/api/search/tags")
    def search(body: TagSearch):
        parts = [p for p in (body.tag_query, body.filter_query) if p and p.strip()]
        require(parts, "VALIDATION_ERROR", status=422)
        with c.store.read() as tx:
            result = w.query(
                tx,
                " AND ".join("(" + p + ")" for p in parts),
                {"library_ids": body.library_ids, "include_hidden": body.include_hidden, "sort": body.sort},
                body.query_schema_version,
                body.label_scope,
                body.cursor,
                body.top_k,
                body.expected_taxonomy_revision,
                body.expected_catalog_revision,
                prediction_scope=body.prediction_scope,
            )
            c.evaluation_workflows.record_development_searches([*parts, result["canonical_text"]])
            with c.store.read() as current_tx:
                w.verify_result(current_tx, result)
            return result | {
                "results": result["items"],
                "returned_count": len(result["items"]),
                "warnings": [],
            }
