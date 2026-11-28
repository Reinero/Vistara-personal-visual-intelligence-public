"""Taxonomy-owned D1 source registry. Multi-source publication remains unavailable."""

from pvi_core.kernel.model_sources import singleton_definition, source_identity
from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import now


class ModelSources:
    def __init__(self, store, repo):
        self.store, self.repo = store, repo

    def get(self, tx, sid):
        rows = self.repo.rows(tx, "tag_model_sources", source_id=sid)
        require(rows, "UNKNOWN_MODEL_SOURCE", status=400)
        row = rows[0]
        require(
            isinstance(row["model_family_key"], str) and 0 < len(row["model_family_key"]) <= 100,
            "SOURCE_BINDING_INVALID",
        )
        expected, key = source_identity(row["model_family_key"])
        require(
            row["source_id"] == expected
            and row["source_key"] == key
            and row["state"] in {"AVAILABLE", "REVOKED", "ARCHIVED"}
            and type(row["revision"]) is int
            and row["revision"] >= 1,
            "SOURCE_BINDING_INVALID",
        )
        return row

    def list(self, tx):
        rows = [self.get(tx, r["source_id"]) for r in self.repo.rows(tx, "tag_model_sources")]
        return sorted(rows, key=lambda r: r["source_key"])

    def ensure(self, tx, manifest, display_name=None):
        family = manifest["tagger_id"]
        sid, key = source_identity(family)
        existing = self.repo.rows(tx, "tag_model_sources", source_id=sid)
        if existing:
            result = self.get(tx, sid)
            require(
                display_name is None or display_name == result["display_name"], "SOURCE_REGISTRATION_CONFLICT"
            )
            return result
        result = dict(
            source_id=sid,
            source_key=key,
            display_name=display_name or family,
            model_family_key=family,
            state="AVAILABLE",
            revision=1,
            created_at=now(),
        )
        self.repo.insert(tx, "tag_model_sources", result)
        self.store.bump(tx, "source_registry")
        self.store.audit(tx, "tags.source.register", sid, {"source_key": key})
        return result

    def register(self, tx, manifest, data):
        sid, key = source_identity(manifest["tagger_id"])
        require(
            data["source_key"] == key
            and data["model_family_key"] == manifest["tagger_id"] == data["tagger_id"],
            "SOURCE_BINDING_INVALID",
            status=422,
        )
        require(data["display_name"].strip(), "VALIDATION_ERROR", status=422)
        return self.ensure(tx, manifest, data["display_name"])

    def bind(self, tx, pid, fingerprint, manifest, requested=None):
        sid, _ = source_identity(manifest["tagger_id"])
        require(requested is None or requested == sid, "SOURCE_BINDING_INVALID", status=422)
        source = self.get(tx, requested) if requested else self.ensure(tx, manifest)
        require(source["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE")
        row = dict(
            profile_id=pid, source_id=sid, fingerprint=fingerprint, model_family_key=manifest["tagger_id"]
        )
        self.repo.insert(tx, "tag_profile_source_links", {**row, "checksum": checksum(row)})
        return sid

    def profile_source(self, tx, pid, fingerprint):
        rows = self.repo.rows(tx, "tag_profile_source_links", profile_id=pid)
        require(rows, "SOURCE_BINDING_INVALID")
        row = rows[0]
        require(
            row["fingerprint"] == fingerprint
            and checksum({k: row[k] for k in ("profile_id", "source_id", "fingerprint", "model_family_key")})
            == row["checksum"],
            "SOURCE_BINDING_INVALID",
        )
        source = self.get(tx, row["source_id"])
        require(row["model_family_key"] == source["model_family_key"], "SOURCE_BINDING_INVALID")
        return source["source_id"]

    def definition(self, tx, identity):
        rows = self.repo.rows(tx, "tag_source_sets", source_set_id=identity)
        require(rows, "SOURCE_SET_INVALID", status=503)
        definition = checked(rows[0]["definition_json"], rows[0]["checksum"])
        require(
            checksum(definition) == identity
            and set(definition) == {"format_version", "aggregation_version", "members", "conflict_groups"}
            and type(definition.get("format_version")) is int
            and definition["format_version"] == 1
            and type(definition.get("aggregation_version")) is int
            and definition["aggregation_version"] == 1,
            "SOURCE_SET_INVALID",
            status=503,
        )
        members = definition.get("members")
        require(
            isinstance(members, list)
            and 1 <= len(members) <= 2
            and all(
                isinstance(m, dict)
                and set(m) == {"source_id", "profile_id"}
                and all(isinstance(v, str) and v for v in m.values())
                for m in members
            ),
            "SOURCE_SET_INVALID",
            status=503,
        )
        require(
            len({m["source_id"] for m in members}) == len(members)
            and len({m["profile_id"] for m in members}) == len(members)
            and members == sorted(members, key=lambda m: m["source_id"]),
            "SOURCE_SET_INVALID",
            status=503,
        )
        groups = definition["conflict_groups"]
        require(
            isinstance(groups, list)
            and len(groups) <= 128
            and all(
                isinstance(g, list)
                and 2 <= len(g) <= 8
                and all(isinstance(cid, str) and cid for cid in g)
                and len(set(g)) == len(g)
                and g == sorted(g)
                for g in groups
            ),
            "SOURCE_SET_INVALID",
            status=503,
        )
        require(
            groups == sorted(groups)
            and len({cid for g in groups for cid in g}) == sum(len(g) for g in groups),
            "SOURCE_SET_INVALID",
            status=503,
        )
        for group in groups:
            for cid in group:
                require(self.repo.rows(tx, "tag_concepts", concept_id=cid), "SOURCE_SET_INVALID", status=503)
        for member in members:
            profiles = self.repo.rows(tx, "tag_prediction_profiles", profile_id=member["profile_id"])
            require(
                profiles
                and self.profile_source(tx, member["profile_id"], profiles[0]["fingerprint"])
                == member["source_id"],
                "SOURCE_BINDING_INVALID",
            )
        return definition

    def pointer(self, tx):
        rows = self.repo.rows(tx, "tag_source_active", singleton=1)
        require(rows, "SOURCE_SET_INVALID", status=503)
        pointer = rows[0]
        require(
            type(pointer["activation_revision"]) is int and pointer["activation_revision"] >= 0,
            "SOURCE_SET_INVALID",
            status=503,
        )
        require(
            pointer["source_set_id"] is None
            or isinstance(pointer["source_set_id"], str)
            and len(pointer["source_set_id"]) == 64,
            "SOURCE_SET_INVALID",
            status=503,
        )
        members = (
            self.definition(tx, pointer["source_set_id"])["members"]
            if pointer["source_set_id"] is not None
            else []
        )
        pid = members[0]["profile_id"] if len(members) == 1 else None
        require(not members or pointer["projection_id"] is not None, "SOURCE_POINTER_MISMATCH", status=503)
        if pointer["projection_id"] is not None:
            header = self.repo.projection_header(tx, pointer["projection_id"])
            require(header is not None and header["profile_id"] == pid, "SOURCE_POINTER_MISMATCH", status=503)
            if header["format_version"] == 3:
                require(
                    header["source_set_id"] == pointer["source_set_id"], "SOURCE_POINTER_MISMATCH", status=503
                )
            else:
                require(len(members) <= 1, "SOURCE_POINTER_MISMATCH", status=503)
        legacy = dict(
            singleton=1,
            profile_id=pid,
            projection_id=pointer["projection_id"],
            activation_revision=pointer["activation_revision"],
        )
        require(
            self.repo.rows(tx, "tag_active", singleton=1) == [legacy], "SOURCE_POINTER_MISMATCH", status=503
        )
        return pointer | {"members": members, "legacy": legacy}

    def active(self, tx):
        pointer = self.pointer(tx)
        require(
            all(self.get(tx, m["source_id"])["state"] == "AVAILABLE" for m in pointer["members"]),
            "SOURCE_SET_INVALID",
            status=503,
        )
        return pointer["legacy"]

    def activity(self, tx, pid):
        pointer = self.pointer(tx)
        return {
            "active": len(pointer["members"]) == 1 and pointer["members"][0]["profile_id"] == pid,
            "active_in_source_set": any(m["profile_id"] == pid for m in pointer["members"]),
            "active_source_set_id": pointer["source_set_id"],
            "activation_revision": pointer["activation_revision"],
        }

    def state(self, tx):
        pointer = self.pointer(tx)
        legacy = pointer["legacy"]
        return {
            "active_source_set_id": pointer["source_set_id"],
            "projection_id": pointer["projection_id"],
            "activation_revision": pointer["activation_revision"],
            "members": self.definition(tx, pointer["source_set_id"])["members"]
            if pointer["source_set_id"]
            else [],
            "legacy_profile_id": legacy["profile_id"],
            "publication_available": True,
            "query_schema_versions": [1, 2],
            "mode": "MULTI_SOURCE" if len(pointer["members"]) > 1 else "SINGLE_PROFILE_COMPATIBILITY",
        }

    def publish_singleton(self, tx, pid, projection_id, activation_revision):
        pointer = self.pointer(tx)
        require(len(pointer["members"]) <= 1, "SOURCE_SET_UPGRADE_REQUIRED")
        current = self.active(tx)  # Reject split pointers before either write.
        require(
            type(activation_revision) is int
            and activation_revision in {current["activation_revision"], current["activation_revision"] + 1}
            and (pid == current["profile_id"] or activation_revision == current["activation_revision"] + 1),
            "SOURCE_SET_CONFLICT",
        )
        header = self.repo.projection_header(tx, projection_id)
        require(header is not None and header["profile_id"] == pid, "SOURCE_POINTER_MISMATCH", status=503)
        identity = None
        if pid:
            p = self.repo.rows(tx, "tag_prediction_profiles", profile_id=pid)[0]
            sid = self.profile_source(tx, pid, p["fingerprint"])
            require(self.get(tx, sid)["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE")
            definition = singleton_definition(sid, pid)
            identity = checksum(definition)
            if not self.repo.rows(tx, "tag_source_sets", source_set_id=identity):
                self.repo.insert(
                    tx,
                    "tag_source_sets",
                    dict(
                        source_set_id=identity,
                        definition_json=canonical(definition),
                        checksum=identity,
                        created_at=now(),
                    ),
                )
            else:
                self.definition(tx, identity)
        self.repo.update(
            tx,
            "tag_source_active",
            {"singleton": 1},
            dict(
                source_set_id=identity, projection_id=projection_id, activation_revision=activation_revision
            ),
        )
        self.repo.update(
            tx,
            "tag_active",
            {"singleton": 1},
            dict(profile_id=pid, projection_id=projection_id, activation_revision=activation_revision),
        )

    def definition_records(self, tx, **filters):
        return self.repo.rows(tx, "tag_source_sets", **filters)

    def add_definition(self, tx, row):
        data = checked(row["definition_json"], row["checksum"])
        require(checksum(data) == row["source_set_id"], "SOURCE_SET_INVALID", status=503)
        self.repo.insert(tx, "tag_source_sets", row)
        self.definition(tx, row["source_set_id"])
        self.store.audit(tx, "tags.source_set.register", row["source_set_id"], {})

    def profile_links(self, tx, **filters):
        return self.repo.rows(tx, "tag_profile_source_links", **filters)

    def transition(self, tx, sid, target, expected_revision):
        source = self.get(tx, sid)
        require(source["revision"] == expected_revision, "SOURCE_STATE_CONFLICT")
        require(target in {"AVAILABLE", "REVOKED", "ARCHIVED"}, "VALIDATION_ERROR", status=422)
        affected = any(m["source_id"] == sid for m in self.pointer(tx)["members"])
        require(target != "ARCHIVED" or not affected, "SOURCE_IN_USE")
        self.repo.update(
            tx, "tag_model_sources", {"source_id": sid}, {"state": target, "revision": expected_revision + 1}
        )
        self.store.bump(tx, "source_registry")
        if affected:
            self.store.bump(tx, "taxonomy")
            setting = self.repo.rows(tx, "tag_prediction_settings", singleton=1)[0]
            self.repo.update(
                tx,
                "tag_prediction_settings",
                {"singleton": 1},
                {"auto_process_new": 0, "revision": setting["revision"] + 1},
            )
        self.store.audit(tx, "tags.source.state", sid, {"state": target})
        return self.get(tx, sid)
