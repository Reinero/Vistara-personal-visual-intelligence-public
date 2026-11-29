from typing import Annotated, Literal

from fastapi import Query, Request
from pydantic import Field, model_validator

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.tagging import IMPORT, PREDICT


class Scope(StrictModel):
    mode: Literal["ALL_ENABLED", "FIXED_IDS"]
    ids: list[str] = Field(default_factory=list, max_length=100000)

    @model_validator(mode="after")
    def valid(self):
        if bool(self.ids) != (self.mode == "FIXED_IDS") or len(set(self.ids)) != len(self.ids):
            raise ValueError("invalid scope")
        return self


class Selection(StrictModel):
    purpose: Literal["PREDICT", "ACTIVATE", "IMPORT"] | None = None
    profile_id: str | None = None
    library_scope: Scope | None = None
    asset_ids: list[str] | None = Field(default=None, min_length=1, max_length=100000)
    include_hidden: bool = False

    @model_validator(mode="after")
    def valid(self):
        if (self.library_scope is None) == (self.asset_ids is None):
            raise ValueError("choose one scope")
        return self


UnitScore = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False, strict=True)]


class Policy(StrictModel):
    thresholds: dict[str, UnitScore]
    enabled_categories: list[str]
    mutual_exclusions: list[list[str]]
    margin: UnitScore


class Profile(StrictModel):
    model_source_id: str | None = None
    tagger_fingerprint: str
    vocabulary_pack_version: str
    policy: Policy


class SourceRegistration(StrictModel):
    source_key: str = Field(min_length=1, max_length=128)
    model_family_key: str = Field(min_length=1, max_length=100)
    tagger_id: str = Field(min_length=1, max_length=100)
    display_name: str = Field(min_length=1, max_length=128)


class Predict(StrictModel):
    selection_id: str
    profile_id: str
    expected_catalog_revision: int = Field(ge=0)
    cache_only: bool = False


class Import(StrictModel):
    selection_id: str
    formats: list[Literal["XMP", "IPTC"]] = Field(min_length=1, max_length=2)


def page(rows, cursor, limit):
    signature = checksum(rows)
    offset = 0
    if cursor:
        try:
            sig, value = cursor.split(":")
            offset = int(value)
            require(sig == signature and offset >= 0, "CURSOR_STALE")
        except (ValueError, TypeError):
            require(False, "INVALID_CURSOR", status=400)
    return {
        "items": rows[offset : offset + limit],
        "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(rows) else None,
    }


def register_tagging(app, c, mutate):
    t = c.tagging

    def write(request, body, fn, status):
        return mutate(
            request, lambda tx: (status, fn(tx, body.model_dump())), authorize=lambda tx: c.tags.available()
        )

    @app.get("/api/tags/prediction-settings")
    def settings():
        with c.store.read() as tx:
            state = c.tag_governance.settings(tx)
            active = c.tags.sources.pointer(tx)["legacy"]
        return {
            **state,
            "enabled": c.tags.enabled,
            "request_available": c.tags.enabled and t.enabled and t.runtime_available,
            "execution_available": c.tags.enabled
            and t.enabled
            and t.runtime_available
            and c.store.worker_online(),
            "active_profile_id": active["profile_id"],
            "activation_available": c.tags.enabled,
            "reason_code": None if c.tags.enabled else "CAPABILITY_DISABLED",
        }

    @app.get("/api/tags/predictors")
    def models():
        c.tags.available()
        with c.store.read() as tx:
            return {"items": c.taggers.models(tx), "next_cursor": None}

    @app.get("/api/tags/vocabularies")
    def vocabularies():
        c.tags.available()
        with c.store.read() as tx:
            return {
                "items": c.tags.vocabularies(tx),
                "next_cursor": None,
            }

    @app.get("/api/tags/model-sources")
    def model_sources(cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        c.tags.available()
        with c.store.read() as tx:
            return page(c.tags.sources.list(tx), cursor, limit)

    @app.post("/api/tags/model-sources")
    def register_source(body: SourceRegistration, request: Request):
        def action(tx, data):
            models = [
                m
                for m in c.taggers.models(tx)
                if m["tagger_id"] == data["tagger_id"] and m["output_dimension"] > 0
            ]
            require(models, "SOURCE_BINDING_INVALID", "必须先登记有效的本地模型声明", 422)
            manifest = c.taggers.manifest(tx, models[0]["fingerprint"])
            return c.tags.sources.register(tx, manifest, data)

        return write(request, body, action, 201)

    @app.get("/api/tags/source-set-state")
    def source_set_state():
        c.tags.available()
        with c.store.read() as tx:
            state = c.tags.sources.state(tx)
            projection = {"current": False, "reason_code": "TAG_PROJECTION_PENDING"}
            validated = None
            read_members = []
            # Management state remains readable when evidence is revoked or invalid.
            try:
                projection = c.tag_governance.projection_status(tx)
                validated = c.tag_governance.projection(tx, required=False, paged=True)
                if validated is None:
                    projection = {**projection, "current": False, "reason_code": "TAG_PROJECTION_PENDING"}
                if projection["current"]:
                    for member in state["members"]:
                        source = c.tags.sources.get(tx, member["source_id"])
                        require(source["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE")
                        profile = c.tags.profile(tx, member["profile_id"])
                        read_members.append({**member, "fingerprint": profile["fingerprint"],
                                             "tagger_id": source["model_family_key"]})
            except PVIError as exc:
                projection = {**projection, "current": False, "reason_code": exc.code}
            coverage = (
                validated["data"].get("publication_coverage") if projection["current"] and validated else None
            )
            return state | {
                "valid": projection["current"],
                "reason_code": projection["reason_code"],
                "read_members": read_members if projection["current"] else [],
                "coverage": coverage,
                "coverage_basis": "FROZEN_PUBLICATION_SELECTION",
                "projection_format": "SOURCE_SET_V3"
                if c.source_sets.current_format3(tx)
                else "LEGACY_SINGLE_PROFILE",
            }

    @app.get("/api/tags/prediction-profiles")
    def profiles(cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        c.tags.available()
        with c.store.read() as tx:
            return page(
                c.tags.profiles(tx),
                cursor,
                limit,
            )

    @app.get("/api/tags/prediction-profiles/{pid}")
    def profile(pid: str):
        with c.store.read() as tx:
            return c.tags.profile(tx, pid)

    @app.post("/api/tags/prediction-profiles")
    def create(body: Profile, request: Request):
        return write(
            request,
            body,
            lambda tx, d: c.tags.create_profile(tx, d, c.taggers.manifest(tx, d["tagger_fingerprint"])),
            201,
        )

    @app.post("/api/tags/predictions/preview-selection")
    def preview(body: Selection):
        return t.preview(body.model_dump())

    @app.post("/api/tags/prediction-runs")
    def predict(body: Predict, request: Request):
        return write(request, body, lambda tx, d: t.queue(tx, PREDICT, d), 202)

    @app.post("/api/tags/legacy-import-runs")
    def legacy(body: Import, request: Request):
        return write(request, body, lambda tx, d: t.queue(tx, IMPORT, d), 202)

    @app.get("/api/tags/prediction-runs")
    def runs(cursor: str | None = None, limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            return page(t.list_runs(tx), cursor, limit)

    def record(tx, rid):
        c.tags.available()
        for kind in (PREDICT, IMPORT):
            for row in t.owner(kind).run_records(tx):
                if row["run_id"] == rid:
                    return kind, row
        require(False, "NOT_FOUND", status=404)

    @app.get("/api/tags/prediction-runs/{rid}")
    def run(rid: str):
        with c.store.read() as tx:
            kind, row = record(tx, rid)
            return t.summary(tx, kind, row)

    @app.get("/api/tags/prediction-runs/{rid}/items")
    def items(rid: str, cursor: str = "", limit: int = Query(50, ge=1, le=200)):
        with c.store.read() as tx:
            _, row = record(tx, rid)
            return c.jobs.items(tx, row["job_id"], cursor, limit)

    @app.get("/api/assets/{aid}/tags")
    def tags(
        aid: str,
        profile_id: str | None = None,
        cursor: str | None = None,
        partition: Literal["predicted", "confirmed", "suppressed"] | None = None,
        partition_cursor: str | None = None,
        limit: int = Query(20, ge=1, le=200),
    ):
        with c.store.read() as tx:
            result = t.asset_tags(tx, aid, profile_id, cursor, limit)
            result["effective_predictions"] = None
            result["projection_status"] = "PENDING"
            try:
                projection = c.tag_governance.projection(tx, paged=True)
                if profile_id is None or profile_id == projection["profile_id"]:
                    load = projection.get("load_assets")
                    data = load([aid]) if load else projection["data"]
                    entry = data["assets"].get(aid, {})

                    def section(name, token=None):
                        values = entry.get(name, [])
                        basis = checksum([aid, projection["projection_id"], name])
                        offset = 0
                        if token:
                            prefix, sep, raw = token.partition(":")
                            require(sep and prefix == basis and raw.isdigit(), "CURSOR_STALE")
                            offset = int(raw)
                        return {
                            "items": values[offset : offset + limit],
                            "next_cursor": f"{basis}:{offset + limit}"
                            if offset + limit < len(values)
                            else None,
                            "total": len(values),
                        }

                    if partition:
                        return section(partition, partition_cursor) | {
                            "partition": partition,
                            "projection_version": projection["projection_id"],
                            "taxonomy_revision": projection["taxonomy_revision"],
                        }
                    sections = {name: section(name) for name in ("predicted", "confirmed", "suppressed")}
                    result.update(
                        effective_predictions=sections["predicted"]["items"],
                        confirmed=sections["confirmed"]["items"],
                        suppressed=sections["suppressed"]["items"],
                        partition_cursors={name: value["next_cursor"] for name, value in sections.items()},
                        partition_counts={name: value["total"] for name, value in sections.items()},
                        warnings=entry.get("warnings", []),
                        projection_version=projection["projection_id"],
                        projection_status="CURRENT",
                        publication="PUBLISHED",
                    )
            except PVIError as e:
                if partition:
                    raise
                result["projection_reason"] = e.code
            if partition:
                require(False, "PROFILE_NOT_ACTIVE")
            return result
