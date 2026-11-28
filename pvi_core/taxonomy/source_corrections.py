"""Scoped append-only corrections owned by taxonomy."""

import json
import unicodedata

from pvi_core.kernel.correction_events import event_scope
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import now, uid

LEGACY_FIELDS = {
    "event_id",
    "asset_id",
    "target_key",
    "action",
    "lane",
    "target_event_id",
    "revision",
    "reason",
    "created_at",
}


def scoped_events(events, key):
    return [e for e in events if event_scope(e) == key]


def effect_stacks(g, events, source_id):
    keys = {"GLOBAL", "LEGACY_NAMESPACE"}
    if source_id:
        keys.add("SOURCE:" + source_id)
    result = []
    for key in sorted(keys):
        stacks, _ = g.folded(scoped_events(events, key))
        result.extend((*k, stack) for k, stack in stacks.items())
    return result


class SourceCorrections:
    def __init__(self, governance):
        self.g, self.tags = governance, governance.tags

    def history(self, tx, aid, cursor=None, limit=50):
        events = self.g.history(tx, aid, all_scopes=True)
        signature = checksum([aid, self.g.store.revision(tx, "taxonomy")])
        offset = 0
        if cursor:
            parts = cursor.split(":")
            require(len(parts) == 2 and parts[0] == signature and parts[1].isdigit(), "CURSOR_STALE")
            offset = int(parts[1])
        current = {}
        revisions = {}
        for key in {event_scope(e) for e in events}:
            stacks, rev = self.g.folded(scoped_events(events, key))
            current[key] = {s[-1]["event_id"] for s in stacks.values() if s}
            revisions[key] = rev
        items = []
        for e in events:
            key = event_scope(e)
            items.append(
                {
                    **e,
                    "target_key": json.loads(e["target_key"]),
                    "target_revision": revisions[key][(aid, e["target_key"])],
                    "can_retract": e["event_id"] in current[key],
                    "retract_api": "/api/tags/corrections"
                    if key == "LEGACY_NAMESPACE"
                    else "/api/tags/corrections/v2",
                }
            )
        return {
            "items": items[offset : offset + limit],
            "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(items) else None,
        }

    def validate_source_target(self, tx, target_key, profile, labels):
        """Shared read-only target admission for single and batch correction previews."""
        vocab = self.tags.vocabulary(tx, profile["vocabulary_version"])
        if "concept_id" in target_key:
            require(
                target_key["concept_id"] in vocab["mappings"].values(),
                "INVALID_CORRECTION_TARGET",
                status=422,
            )
        else:
            require(labels is not None, "SOURCE_CONTEXT_CHANGED")
            raw = json.loads(self.g.target(tx, target_key))
            require(
                raw["namespace"] == unicodedata.normalize("NFC", vocab["namespace"])
                and any(
                    unicodedata.normalize("NFC", label["name"]) == raw["raw_tag"]
                    and unicodedata.normalize("NFC", label["category"]) == raw["raw_category"]
                    for label in labels
                ),
                "INVALID_CORRECTION_TARGET",
                status=422,
            )

    def correct(self, tx, data, labels=None):
        self.g.available()
        scope, sid = data["scope"], data.get("model_source_id")
        require(
            scope in {"GLOBAL", "SOURCE"}
            and (isinstance(sid, str) and bool(sid) if scope == "SOURCE" else sid is None),
            "CORRECTION_SCOPE_INVALID",
            status=422,
        )
        target = self.g.target(tx, data["target_key"])
        require(
            scope != "GLOBAL" or set(data["target_key"]) == {"concept_id"},
            "CORRECTION_SCOPE_INVALID",
            status=422,
        )
        require(
            scope != "SOURCE" or data["action"] != "ADD_CONFIRMED", "CORRECTION_SCOPE_INVALID", status=422
        )
        if scope == "GLOBAL" and data["action"] != "RETRACT":
            if data.get("expected_profile_id"):
                self.tags.profile(tx, data["expected_profile_id"])
            if data.get("expected_source_set_id"):
                self.tags.sources.definition(tx, data["expected_source_set_id"])
        key = "SOURCE:" + sid if sid else "GLOBAL"
        events = scoped_events(self.g.history(tx, data["asset_id"], all_scopes=True), key)
        stacks, revisions = self.g.folded(events)
        revision = revisions.get((data["asset_id"], target), 0)
        require(revision == data["expected_target_revision"], "CORRECTION_REVISION_CONFLICT")
        parent = data.get("target_event_id")
        if data["action"] == "RETRACT":
            prior = next((e for e in events if e["event_id"] == parent and e["target_key"] == target), None)
            require(prior is not None, "CORRECTION_NOT_CURRENT")
            lane = prior["lane"]
            stack = stacks.get((data["asset_id"], target, lane), [])
            require(stack and stack[-1]["event_id"] == parent, "CORRECTION_NOT_CURRENT")
        else:
            require(parent is None, "INVALID_CORRECTION_TARGET", status=422)
            lane = "confirmed" if data["action"] == "ADD_CONFIRMED" else "suppression"
            if sid:
                source = self.tags.sources.get(tx, sid)
                require(source["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE")
                require(
                    data.get("context_kind") in {"DRAFT", "PUBLISHED"} and data.get("expected_profile_id"),
                    "SOURCE_CONTEXT_CHANGED",
                )
                p = self.tags.profile(tx, data["expected_profile_id"])
                require(p["model_source_id"] == sid, "SOURCE_CONTEXT_CHANGED")
                pointer = self.tags.sources.pointer(tx)
                if data["context_kind"] == "PUBLISHED":
                    require(
                        data.get("expected_source_set_id") == pointer["source_set_id"]
                        and {"source_id": sid, "profile_id": p["profile_id"]} in pointer["members"],
                        "SOURCE_CONTEXT_CHANGED",
                    )
                else:
                    require(data.get("expected_source_set_id") is None, "SOURCE_CONTEXT_CHANGED")
                self.validate_source_target(tx, data["target_key"], p, labels)
        context = prior if data["action"] == "RETRACT" else data
        row = {
            "event_id": uid(),
            "asset_id": data["asset_id"],
            "target_key": target,
            "action": data["action"],
            "lane": lane,
            "target_event_id": parent,
            "revision": revision + 1,
            "reason": data.get("reason", ""),
            "created_at": now(),
            "event_format_version": 2,
            "scope": scope,
            "scope_key": key,
            "model_source_id": sid,
            "context_kind": context.get("context_kind"),
            "expected_profile_id": context.get("expected_profile_id"),
            "expected_source_set_id": context.get("expected_source_set_id"),
        }
        self.g.repo.insert(tx, "tag_correction_events", row)
        self.g.store.bump(tx, "taxonomy")
        self.g.store.audit(
            tx,
            "tags.correct.v2",
            row["event_id"],
            {"asset_id": row["asset_id"], "scope": scope, "source_id": sid},
        )
        return row | {"target_key": json.loads(target), "projection_status": "PENDING"}
