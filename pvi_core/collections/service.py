from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import now, uid


class Collections:
    def __init__(self, store, records, enabled=False):
        self.store, self.records, self.enabled = store, records, enabled

    def available(self):
        require(self.enabled, "CAPABILITY_DISABLED", "智能相册模块未启用", 503)

    @staticmethod
    def public(row):
        definition = checked(row["definition_json"], row["checksum"])
        require(isinstance(definition.get("name"), str), "TAG_ARTIFACT_INVALID")
        refs = definition.pop("_resolved_concept_ids", [])
        bindings = definition.pop("_resolved_concept_bindings", None)
        return {k: v for k, v in row.items() if k not in {"definition_json", "checksum"}} | {
            "name": definition["name"],
            "definition": definition,
            "resolved_concept_ids": refs,
            "resolved_concept_bindings": bindings,
            "count": None,
            "count_status": "NOT_COMPUTED",
            "dynamic": True,
        }

    def get(self, tx, identity):
        self.available()
        rows = self.records.rows(tx, identity)
        require(rows, "NOT_FOUND", status=404)
        return self.public(rows[0])

    def list(self, tx, state="ACTIVE", cursor=None, limit=50):
        self.available()
        rows = self.records.rows(tx)
        digest = checksum({"state": state, "rows": [(r["album_id"], r["revision"]) for r in rows]})
        offset = 0
        if cursor:
            try:
                signature, raw = cursor.split(":")
                offset = int(raw)
                require(signature == digest and offset >= 0, "CURSOR_STALE")
            except (ValueError, TypeError):
                require(False, "INVALID_CURSOR", status=400)
        rows = [r for r in rows if state == "ALL" or r["state"] == state]
        return {
            "items": [self.public(r) for r in rows[offset : offset + limit]],
            "next_cursor": f"{digest}:{offset + limit}" if offset + limit < len(rows) else None,
        }

    def save(
        self,
        tx,
        definition=None,
        identity=None,
        expected=None,
        state=None,
        name=None,
        concept_refs=None,
        concept_bindings=None,
    ):
        self.available()
        old = self.get(tx, identity) if identity else None
        require(old is None or old["revision"] == expected, "ALBUM_REVISION_CONFLICT")
        value = definition if definition is not None else dict(old["definition"])
        if name is not None:
            value = {**value, "name": name}
        value = {
            **value,
            "_resolved_concept_bindings": (
                concept_bindings
                if concept_bindings is not None
                else old["resolved_concept_bindings"]
                if old
                else {}
            ),
            "_resolved_concept_ids": (
                sorted(set(concept_refs))
                if concept_refs is not None
                else old["resolved_concept_ids"]
                if old
                else []
            ),
        }
        stamp = now()
        row = {
            "album_id": identity or uid(),
            "revision": old["revision"] + 1 if old else 1,
            "state": state or (old["state"] if old else "ACTIVE"),
            "definition_json": canonical(value),
            "checksum": checksum(value),
            "created_at": old["created_at"] if old else stamp,
            "updated_at": stamp,
        }
        self.records.save(tx, row, old is None)
        self.store.audit(
            tx, "collections.save", row["album_id"], {"revision": row["revision"], "state": row["state"]}
        )
        return self.public(row)
