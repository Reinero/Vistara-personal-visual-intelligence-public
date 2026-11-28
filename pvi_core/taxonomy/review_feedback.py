"""Taxonomy-owned suggestions, explicitly not confirmed tags or evaluation labels."""

import json

from pvi_core.kernel.tag_types import canonical, require
from pvi_core.kernel.types import now, uid


class ReviewFeedback:
    def __init__(self, taxonomy):
        self.tags = taxonomy
        self.repo = taxonomy.repo

    def list(self, tx, asset_id):
        self.tags.available()
        return [
            {
                **{
                    k: v
                    for k, v in r.items()
                    if k not in {"profiles_json", "sources_json", "review_context_version", "source_set_id"}
                },
                **(
                    {
                        "review_context_version": 2,
                        "source_ids": json.loads(r["sources_json"]),
                        "source_set_id": r["source_set_id"],
                    }
                    if r.get("review_context_version") == 2
                    else {}
                ),
                "profile_ids": json.loads(r["profiles_json"]),
            }
            for r in sorted(
                self.repo.rows(tx, "tag_review_feedback", asset_id=asset_id),
                key=lambda r: (r["created_at"], r["feedback_id"]),
            )
        ]

    def create(self, tx, data):
        self.tags.available()
        message = data["message"].strip()
        require(0 < len(message) <= 2000, "VALIDATION_ERROR", status=422)
        row = dict(
            feedback_id=uid(),
            asset_id=data["asset_id"],
            kind=data["kind"],
            message=message,
            profiles_json=canonical(data["profile_ids"]),
            state="OPEN",
            revision=1,
            created_at=now(),
            retracted_at=None,
        )
        if data.get("review_context_version") == 2:
            row.update(
                review_context_version=2,
                sources_json=canonical(data["source_ids"]),
                source_set_id=data.get("source_set_id"),
            )
        self.repo.insert(tx, "tag_review_feedback", row)
        self.tags.store.audit(
            tx, "tags.review.feedback", row["feedback_id"], {"asset_id": row["asset_id"], "kind": row["kind"]}
        )
        return next(r for r in self.list(tx, data["asset_id"]) if r["feedback_id"] == row["feedback_id"])

    def retract(self, tx, identity, revision):
        self.tags.available()
        rows = self.repo.rows(tx, "tag_review_feedback", feedback_id=identity)
        require(rows, "NOT_FOUND", status=404)
        row = rows[0]
        require(row["revision"] == revision and row["state"] == "OPEN", "FEEDBACK_REVISION_CONFLICT")
        self.repo.update(
            tx,
            "tag_review_feedback",
            {"feedback_id": identity},
            {"revision": revision + 1, "state": "RETRACTED", "retracted_at": now()},
        )
        self.tags.store.audit(tx, "tags.review.retract", identity, {"asset_id": row["asset_id"]})
        return next(r for r in self.list(tx, row["asset_id"]) if r["feedback_id"] == identity)
