import time
from threading import Lock

from pvi_core.collections.mixed_rule import base_only, validate_mixed_rule
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, uid
from pvi_core.workflows.catalog_query import CatalogQuery


class AlbumWorkflows:
    def __init__(self, store, collections, assets, tags, query, exposure):
        self.store, self.collections, self.assets, self.tags, self.query, self.exposure = (
            store,
            collections,
            assets,
            tags,
            query,
            exposure,
        )
        self.previews = {}
        self.lock = Lock()
        self.catalog_query = CatalogQuery(store, assets, query)

    def stamp(self, tx, definition=None):
        if definition is not None and base_only(definition):
            return {k: self.store.revision(tx, k) for k in ("catalog", "asset_user", "capability")}
        active = self.tags.tags.sources.pointer(tx)
        return {
            "catalog": self.store.revision(tx),
            "asset_user": self.store.revision(tx, "asset_user"),
            "taxonomy": self.store.revision(tx, "taxonomy"),
            "capability": self.store.revision(tx, "capability"),
            "projection": active["projection_id"],
            "source_registry": self.store.revision(tx, "source_registry"),
            "source_set": active["source_set_id"],
            "activation": active["activation_revision"],
        }

    def normalize(self, tx, definition):
        self.collections.available()
        if isinstance(definition, dict) and definition.get("version") == 3:
            validate_mixed_rule(definition)
            if base_only(definition):
                return definition, {
                    "expression": definition["filter_expression"],
                    "canonical_text": "",
                    "resolved_refs": [],
                }
            result = self.tags.normalize(tx, expression=definition["filter_expression"])
            return {**definition, "filter_expression": result["expression"]}, result
        # Durable definitions may originate from an older backup, not just the API.
        # Validate before interpreting them: malformed rules must never broaden scope.
        required = {
            "version",
            "name",
            "query_schema_version",
            "label_scope",
            "filter_expression",
            "library_scope",
            "include_hidden",
            "sort",
        }
        if isinstance(definition, dict) and definition.get("version") == 2:
            required.add("prediction_scope")
        require(
            isinstance(definition, dict) and set(definition) == required,
            "ALBUM_DEFINITION_UNSUPPORTED",
            status=422,
        )
        scope = definition["library_scope"]
        require(
            isinstance(definition["name"], str)
            and 1 <= len(definition["name"]) <= 100
            and definition["label_scope"] in ("EFFECTIVE", "CONFIRMED", "PREDICTED")
            and type(definition["include_hidden"]) is bool
            and definition["sort"] in ("imported_desc", "imported_asc")
            and isinstance(scope, dict)
            and set(scope) == {"mode", "ids"}
            and scope["mode"] in ("ALL_ENABLED", "FIXED_IDS")
            and isinstance(scope["ids"], list)
            and len(scope["ids"]) <= 100000
            and all(isinstance(lid, str) for lid in scope["ids"])
            and len(set(scope["ids"])) == len(scope["ids"])
            and bool(scope["ids"]) == (scope["mode"] == "FIXED_IDS"),
            "ALBUM_DEFINITION_UNSUPPORTED",
            status=422,
        )
        require(
            type(definition["version"]) is int
            and type(definition["query_schema_version"]) is int
            and (definition["version"], definition["query_schema_version"]) in {(1, 2), (2, 3)},
            "ALBUM_DEFINITION_UNSUPPORTED",
            status=422,
        )
        result = self.tags.normalize(tx, expression=definition["filter_expression"])
        label = self.tags.mode(definition["query_schema_version"], definition["label_scope"])
        from pvi_core.taxonomy.multi_source_query import validate_scope

        prediction = validate_scope(
            definition["query_schema_version"], label, definition.get("prediction_scope")
        )
        if definition["version"] == 2:
            definition = {**definition, "prediction_scope": prediction}
        require(result["expression"]["root"] is not None, "EMPTY_ALBUM_RULE", status=422)
        return {**definition, "filter_expression": result["expression"]}, result

    def bindings(self, tx, normalized):
        refs = set(normalized["resolved_refs"])
        if not refs:
            return {}
        return {c["slug"]: c["concept_id"] for c in self.tags.concepts(tx) if c["concept_id"] in refs}

    def validate_saved(self, tx, album):
        try:
            _, normalized = self.normalize(tx, album["definition"])
            if not base_only(album["definition"]) and album["definition"]["query_schema_version"] != 3:
                self.query.check_legacy_scope(
                    tx, normalized["expression"]["root"], album["definition"]["label_scope"]
                )
                if album["definition"]["version"] == 3:
                    self.query.query_data(
                        tx,
                        album["definition"]["query_schema_version"],
                        album["definition"]["label_scope"],
                        album["definition"]["prediction_scope"],
                        self.query.uses_model(normalized["expression"]["root"]),
                    )
            elif not base_only(album["definition"]):
                self.query.query_data(
                    tx,
                    3,
                    album["definition"]["label_scope"],
                    album["definition"]["prediction_scope"],
                    self.query.uses_model(normalized["expression"]["root"]),
                )
            require(
                sorted(set(normalized["resolved_refs"])) == album["resolved_concept_ids"]
                and self.bindings(tx, normalized) == album["resolved_concept_bindings"],
                "QUERY_INVALID",
                "相册概念引用已改变，需重新预览规则",
                409,
            )
        except PVIError as e:
            if e.code in {
                "UNKNOWN_CONCEPT",
                "AMBIGUOUS_ALIAS",
                "QUERY_SCHEMA_UNSUPPORTED",
                "QUERY_SYNTAX",
                "QUERY_TOO_COMPLEX",
                "EMPTY_ALBUM_RULE",
                "ALBUM_DEFINITION_UNSUPPORTED",
                "QUERY_SCOPE_INVALID",
                "QUERY_VERSION_CONFLICT",
            }:
                raise PVIError("QUERY_INVALID", "相册规则需要编辑，不能自动放宽", 409) from e
            raise

    def scope(self, tx, definition):
        libraries = {library["library_id"]: library for library in self.assets.libraries(tx)}
        scope = definition["library_scope"]
        if scope["mode"] == "ALL_ENABLED":
            return [], "AVAILABLE", []
        ids = scope["ids"]
        active = [lid for lid in ids if lid in libraries and libraries[lid]["enabled"]]
        missing = [lid for lid in ids if lid not in active]
        return (
            active,
            "SCOPE_UNAVAILABLE" if not active else "SCOPE_PARTIAL" if missing else "AVAILABLE",
            missing,
        )

    def execute(
        self, tx, definition, cursor=None, limit=50, deadline=None, navigation=None, candidate_ids=None
    ):
        value, normalized = self.normalize(tx, definition)
        ids, state, unavailable = self.scope(tx, value)
        if value["version"] == 3:
            result = self.catalog_query.execute(
                tx,
                {
                    "filters": value["browse_filters"] | {"library_ids": ids},
                    "query_schema_version": value["query_schema_version"],
                    "label_scope": value["label_scope"],
                    "prediction_scope": value["prediction_scope"],
                    "cursor": cursor,
                    "limit": limit,
                },
                expression=normalized["expression"],
                empty_scope=state == "SCOPE_UNAVAILABLE",
                navigation=navigation,
                candidate_ids=candidate_ids,
                deadline=deadline,
            )
        else:
            result = self.query.query(
                tx,
                None,
                {"library_ids": ids, "include_hidden": value["include_hidden"], "sort": value["sort"]},
                value["query_schema_version"],
                value["label_scope"],
                cursor,
                limit,
                expression=normalized["expression"],
                empty_scope=state == "SCOPE_UNAVAILABLE",
                deadline=deadline,
                prediction_scope=value.get("prediction_scope"),
                navigation=navigation,
                candidate_ids=candidate_ids,
            )
        return result | {
            "scope_status": state,
            "unavailable_library_ids": unavailable,
            "library_scope": value["library_scope"],
        }

    def preview(self, definition):
        with self.store.read() as tx:
            value, normalized = self.normalize(tx, definition)
            if value["library_scope"]["mode"] == "FIXED_IDS":
                for lid in value["library_scope"]["ids"]:
                    self.assets.library(tx, lid)
            try:
                result = self.execute(tx, value, limit=1, deadline=time.monotonic() + 2)
                result["count_status"] = "EXACT"
            except PVIError as e:
                if e.code != "COUNT_BUDGET_EXCEEDED":
                    raise
                # Query validated the projection and rule before entering its bounded scan.
                # Retain that generation, but never turn an unfinished count into zero.
                projection, data, source_meta = self.query.query_data(
                    tx,
                    value["query_schema_version"],
                    value["label_scope"],
                    value.get("prediction_scope"),
                    self.query.uses_model(normalized["expression"]["root"]),
                )
                _, scope_status, missing = self.scope(tx, value)
                result = {
                    "count": None,
                    "unknown_count": None,
                    "count_status": "UNAVAILABLE",
                    "reason_code": e.code,
                    "canonical_text": normalized["canonical_text"],
                    "normalized_expression": normalized["expression"],
                    **source_meta,
                    "query_schema_version": value["query_schema_version"],
                    "label_scope": value["label_scope"],
                    "catalog_revision": self.store.revision(tx),
                    "taxonomy_revision": self.store.revision(tx, "taxonomy"),
                    "capability_revision": self.store.revision(tx, "capability"),
                    "projection_version": projection["projection_id"],
                    "prediction_profile_id": data["profile_id"],
                    "policy_checksum": data["policy_checksum"],
                    "scope_status": scope_status,
                    "unavailable_library_ids": missing,
                    "library_scope": value["library_scope"],
                }
            stamp = self.stamp(tx, value)
        self.exposure([normalized["canonical_text"]])
        with self.store.read() as tx:
            self.verify_result(tx, result)
            require(self.stamp(tx, value) == stamp, "QUERY_CONTEXT_CHANGED")
        token = uid()
        with self.lock:
            self.previews = {k: v for k, v in self.previews.items() if v["expires"] > time.monotonic()}
            require(len(self.previews) < 128, "PREVIEW_CAPACITY_EXCEEDED", status=429)
            self.previews[token] = {
                "expires": time.monotonic() + 600,
                "definition": checksum(value),
                "stamp": stamp,
            }
        return {k: v for k, v in result.items() if k not in {"items", "next_cursor"}} | {
            "preview_token": token,
            "expires_in_seconds": 600,
            "definition": value,
        }

    def save(self, tx, definition, token, identity=None, expected=None, name=None):
        value, normalized = self.normalize(tx, definition)
        if name is not None:
            value["name"] = name
        with self.lock:
            preview = self.previews.get(token)
        require(
            preview
            and preview["expires"] > time.monotonic()
            and preview["definition"] == checksum(value)
            and preview["stamp"] == self.stamp(tx, value),
            "ALBUM_PREVIEW_STALE",
        )
        # Never consume the token: idempotent retries are resolved by the common receipt layer.
        return self.collections.save(
            tx,
            value,
            identity,
            expected,
            concept_refs=normalized["resolved_refs"],
            concept_bindings=self.bindings(tx, normalized),
        )

    def items(self, identity, cursor=None, limit=50):
        with self.store.read() as tx:
            album = self.collections.get(tx, identity)
            require(album["state"] == "ACTIVE", "ALBUM_ARCHIVED")
            inner = cursor
            if cursor:
                prefix, sep, inner = cursor.partition("~")
                require(sep and prefix == f"{identity}:{album['revision']}", "CURSOR_STALE")
            try:
                self.validate_saved(tx, album)
                result = self.execute(tx, album["definition"], inner, limit)
            except PVIError as e:
                if e.code in {
                    "UNKNOWN_CONCEPT",
                    "QUERY_SCHEMA_UNSUPPORTED",
                    "QUERY_SYNTAX",
                    "ALBUM_DEFINITION_UNSUPPORTED",
                }:
                    raise PVIError("QUERY_INVALID", "相册规则需要编辑，不能自动放宽", 409) from e
                raise
        self.exposure([result["canonical_text"]])
        with self.store.read() as tx:
            require(self.collections.get(tx, identity)["revision"] == album["revision"], "CURSOR_STALE")
            self.verify_result(tx, result)
        if result["next_cursor"]:
            result["next_cursor"] = f"{identity}:{album['revision']}~{result['next_cursor']}"
        return result | {"album_id": identity, "album_revision": album["revision"]}

    def verify_result(self, tx, result):
        if "query_kind" in result:
            self.catalog_query.verify_result(tx, result)
        else:
            self.query.verify_result(tx, result)
