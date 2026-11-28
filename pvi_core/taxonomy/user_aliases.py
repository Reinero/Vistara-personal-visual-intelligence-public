"""Store-scoped query aliases, separate from immutable model vocabularies."""

import json
import unicodedata

from sqlalchemy import text

from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError, now, uid


class UserTagAliases:
    def __init__(self, governance):
        self.g = governance
        self.repo = governance.repo
        self.store = governance.store

    def rows(self, tx, concept_id=None, *, history=False):
        self.g.available()
        filters = {"concept_id": concept_id} if concept_id is not None else {}
        rows = self.repo.rows(tx, "tag_user_aliases", **filters)
        return sorted(
            (row for row in rows if history or row["retracted_revision"] is None),
            key=lambda row: row["created_revision"],
        )

    def context(self, tx):
        return {
            "store_id": self.store.local_user(tx),
            "revision": self.store.revision(tx, "tag_aliases"),
            "taxonomy_revision": self.store.revision(tx, "taxonomy"),
        }

    def raw_mappings(self, tx):
        rows = tx.connection.execute(
            text("SELECT value FROM app_state WHERE name GLOB 'catalogue_mapping_*'")
        )
        return [record for (value,) in rows if (record := json.loads(value)).get("name")]

    @staticmethod
    def normalized(alias):
        alias = unicodedata.normalize("NFC", alias)
        require(
            0 < len(alias) <= 512 and alias == alias.strip() and "\x00" not in alias,
            "ALIAS_INVALID",
            "别名必须为非空文本，且首尾不能有空白",
            422,
        )
        return alias

    def resolve(self, tx, alias):
        alias = self.normalized(alias)
        users = [
            row
            for row in self.repo.rows(tx, "tag_user_aliases", alias=alias)
            if row["retracted_revision"] is None
        ]
        matches = []
        for concept in self.g.concepts(tx):
            if alias in [concept["slug"], concept["display_name"], *concept["aliases"]]:
                matches.append({"origin": "CATALOGUE", "concept": concept, "record": None})
            matches.extend(
                {"origin": "USER", "concept": concept, "record": row}
                for row in users
                if row["concept_id"] == concept["concept_id"]
            )
        concepts = {match["concept"]["concept_id"] for match in matches}
        state = "UNREGISTERED" if not concepts else "RESOLVED" if len(concepts) == 1 else "AMBIGUOUS"
        raw = {r["raw_tag"] for r in self.raw_mappings(tx) if r["name"] == alias}
        if raw:
            state = "RAW_RESOLVED" if not concepts and len(raw) == 1 else "AMBIGUOUS"
        return self.context(tx) | {
            "alias": alias,
            "status": state,
            "matches": matches,
            "raw_targets": sorted(raw),
        }

    def preview(self, tx, alias, concept_id):
        result = self.resolve(tx, alias)
        concept = self.g.concept(tx, concept_id)
        return result | {"concept": concept, "can_add": result["status"] == "UNREGISTERED"}

    def guard(self, tx, expected_revision, expected_taxonomy_revision):
        context = self.context(tx)
        require(
            expected_revision == context["revision"]
            and expected_taxonomy_revision == context["taxonomy_revision"],
            "ALIAS_CONTEXT_CHANGED",
            "词表或用户别名已更新，请重新预览",
        )

    def add(self, tx, data):
        self.guard(tx, data["expected_revision"], data["expected_taxonomy_revision"])
        preview = self.preview(tx, data["alias"], data["concept_id"])
        if not preview["can_add"]:
            raise PVIError("ALIAS_CONFLICT", "别名已被登记", 409, matches=preview["matches"])
        revision = self.store.bump(tx, "tag_aliases")
        row = {
            "alias_id": uid(),
            "alias": preview["alias"],
            "concept_id": data["concept_id"],
            "created_revision": revision,
            "created_at": now(),
            "retracted_revision": None,
            "retracted_at": None,
        }
        self.repo.insert(tx, "tag_user_aliases", row)
        self.store.audit(
            tx, "tags.alias.add", row["alias_id"], {"concept_id": row["concept_id"], "revision": revision}
        )
        return self.context(tx) | {"record": row}

    def retract(self, tx, alias_id, data):
        self.guard(tx, data["expected_revision"], data["expected_taxonomy_revision"])
        key = {"alias_id": alias_id}
        rows = self.repo.rows(tx, "tag_user_aliases", **key)
        require(rows, "ALIAS_NOT_FOUND", status=404)
        require(rows[0]["retracted_revision"] is None, "ALIAS_ALREADY_RETRACTED")
        revision = self.store.bump(tx, "tag_aliases")
        changes = {"retracted_revision": revision, "retracted_at": now()}
        self.repo.update(tx, "tag_user_aliases", key, changes)
        self.store.audit(tx, "tags.alias.retract", alias_id, {"revision": revision})
        return self.context(tx) | {"record": rows[0] | changes}
