"""Small synchronous scoped corrections over a read-only fixed selection.

Existing correction events and operation receipts are the durable authorities.
This does not claim the organization batch owner or create background jobs.
"""

from pvi_core.kernel.correction_events import event_scope
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError

PATH = "/api/tags/corrections/v2/batch"


class BatchCorrections:
    def __init__(self, container):
        self.c = container
        self.g = container.tag_governance

    def selection(self, tx, data):
        self.g.available()
        selection = self.c.selections.get(tx, data["selection_id"])
        require(selection["selection_schema_version"] == 1, "SELECTION_PURPOSE_MISMATCH", status=422)
        require(selection["state"] == "READY" and not selection["usage"], "SELECTION_NOT_READY")
        require(selection["revision"] == data["expected_selection_revision"], "REVISION_CONFLICT")
        require(selection["snapshot_checksum"] == data["snapshot_checksum"], "SELECTION_CHECKSUM_MISMATCH")
        items = self.c.selections.selection_snapshot(tx, data["selection_id"])["items"]
        require(0 < len(items) <= 200, "CORRECTION_BATCH_TOO_LARGE", status=422)
        return items

    def command(self, tx, data):
        target = self.g.target(tx, data["target_key"])
        scope, sid = data["scope"], data["model_source_id"]
        require(
            (scope == "GLOBAL" and sid is None and set(data["target_key"]) == {"concept_id"})
            or (scope == "SOURCE" and bool(sid) and data["action"] == "SUPPRESS_PREDICTION"),
            "CORRECTION_SCOPE_INVALID",
            status=422,
        )
        labels = None
        if scope == "SOURCE":
            source = self.c.tags.sources.get(tx, sid)
            require(source["state"] == "AVAILABLE", "SOURCE_SCOPE_UNAVAILABLE")
            require(data["expected_profile_id"] and data["context_kind"], "SOURCE_CONTEXT_CHANGED")
            profile = self.c.tags.profile(tx, data["expected_profile_id"])
            require(profile["model_source_id"] == sid, "SOURCE_CONTEXT_CHANGED")
            pointer = self.c.tags.sources.pointer(tx)
            require(
                (data["context_kind"] == "DRAFT" and data["expected_source_set_id"] is None)
                or (
                    data["context_kind"] == "PUBLISHED"
                    and data["expected_source_set_id"] == pointer["source_set_id"]
                    and {"source_id": sid, "profile_id": profile["profile_id"]} in pointer["members"]
                ),
                "SOURCE_CONTEXT_CHANGED",
            )
            labels = self.c.taggers.manifest(tx, profile["fingerprint"])["label_data"]
            self.g.source_corrections.validate_source_target(tx, data["target_key"], profile, labels)
        return target, labels

    def preview(self, tx, data):
        anchors = self.selection(tx, data)
        target, _ = self.command(tx, data["command"])
        command = data["command"]
        key = "SOURCE:" + command["model_source_id"] if command["scope"] == "SOURCE" else "GLOBAL"
        eligibility = self.c.assets.organization_selection_status(tx, anchors)
        blocked = self.c.ingest_tagging.protection.blocked(tx, anchors)
        eligibility.update({aid: "PROTECTED_EVALUATION_ASSET" for aid in blocked})
        items = []
        for anchor in anchors:
            aid = anchor["asset_id"]
            events = [e for e in self.g.history(tx, aid, all_scopes=True) if event_scope(e) == key]
            _, revisions = self.g.folded(events)
            items.append({"asset_id": aid, "expected_target_revision": revisions.get((aid, target), 0)})
        frozen = {**data, "items": items}
        return {**frozen, "preview_checksum": checksum(frozen), "eligibility": eligibility}

    def apply(self, tx, data, operation_key):
        anchors = self.selection(tx, data)
        _, labels = self.command(tx, data["command"])
        frozen = {k: v for k, v in data.items() if k != "preview_checksum"}
        require(checksum(frozen) == data["preview_checksum"], "CORRECTION_PREVIEW_MISMATCH")
        ids = [a["asset_id"] for a in anchors]
        require([a["asset_id"] for a in data["items"]] == ids, "CORRECTION_SELECTION_MISMATCH")
        statuses = self.c.assets.organization_selection_status(tx, anchors)
        blocked = self.c.ingest_tagging.protection.blocked(tx, anchors)
        statuses.update({aid: "PROTECTED_EVALUATION_ASSET" for aid in blocked})
        results = []
        for item, anchor in zip(data["items"], anchors, strict=True):
            aid = item["asset_id"]
            if statuses[aid] not in {"AVAILABLE", "ORGANIZATION_CHANGED"}:
                results.append({"asset_id": aid, "outcome": "SKIPPED", "reason_code": statuses[aid]})
                continue
            try:
                with tx.connection.begin_nested():
                    event = self.g.source_corrections.correct(
                        tx,
                        {**data["command"], **item, "event_format_version": 2, "target_event_id": None},
                        labels,
                    )
                results.append({"asset_id": aid, "outcome": "SUCCESS", "event": event, "anchor": anchor})
            except PVIError as exc:
                results.append(
                    {
                        "asset_id": aid,
                        "outcome": "CONFLICT" if exc.status == 409 else "FAILED",
                        "reason_code": exc.code,
                    }
                )
        return self.receipt(
            tx,
            operation_key,
            "APPLY",
            data["command"],
            results,
            {"selection_id": data["selection_id"], "snapshot_checksum": data["snapshot_checksum"]},
        )

    def receipt(self, tx, operation_key, phase, command, results, extra):
        successes = sum(item["outcome"] == "SUCCESS" for item in results)
        result = {
            "batch_correction_schema_version": 1,
            "operation_key": operation_key,
            "phase": phase,
            "command": command,
            "results": results,
            "success_count": successes,
            "rebuild": self.c.tag_projection.after_facts(tx) if successes else None,
            **extra,
        }
        return result | {"result_checksum": checksum(result)}

    def undo(self, tx, data, operation_key):
        self.g.available()
        receipt = self.c.store.resolve("POST", PATH, data["operation_key"])
        require(receipt["state"] == "FOUND", "CORRECTION_RECEIPT_NOT_FOUND")
        original = receipt["result"]
        require(
            original.get("phase") == "APPLY" and original.get("batch_correction_schema_version") == 1,
            "CORRECTION_RECEIPT_INVALID",
        )
        require(
            original["result_checksum"]
            == data["expected_result_checksum"]
            == checksum({k: v for k, v in original.items() if k != "result_checksum"}),
            "CORRECTION_RECEIPT_INVALID",
        )
        results = []
        for row in original["results"]:
            if row["outcome"] != "SUCCESS":
                continue
            prior = row["event"]
            aid = prior["asset_id"]
            # Undo is tied to the original committed event, not a now-expired selection.
            try:
                anchor = row["anchor"]
                status = self.c.assets.organization_selection_status(tx, [anchor])[aid]
                require(status in {"AVAILABLE", "ORGANIZATION_CHANGED"}, status)
                require(
                    aid not in self.c.ingest_tagging.protection.blocked(tx, [anchor]),
                    "PROTECTED_EVALUATION_ASSET",
                )
                with tx.connection.begin_nested():
                    event = self.g.source_corrections.correct(
                        tx,
                        {
                            "event_format_version": 2,
                            "asset_id": aid,
                            "scope": prior["scope"],
                            "model_source_id": prior["model_source_id"],
                            "target_key": prior["target_key"],
                            "action": "RETRACT",
                            "target_event_id": prior["event_id"],
                            "expected_target_revision": prior["revision"],
                            "reason": "撤回本次批量纠错",
                        },
                    )
                results.append({"asset_id": aid, "outcome": "SUCCESS", "event": event})
            except PVIError as exc:
                results.append({"asset_id": aid, "outcome": "CONFLICT", "reason_code": exc.code})
        require(results, "NO_CORRECTIONS_TO_UNDO")
        return self.receipt(
            tx,
            operation_key,
            "UNDO",
            original["command"],
            results,
            {"original_operation_key": data["operation_key"]},
        )
