"""Read-only candidate comparison; reuse the projection policy without publication."""

import json

from pvi_core.kernel.tag_types import require
from pvi_core.taxonomy.review_feedback import ReviewFeedback
from pvi_core.taxonomy.source_corrections import effect_stacks, scoped_events


class TagReview:
    def __init__(self, store, assets, vision, tags, governance):
        self.store, self.assets, self.vision, self.tags, self.g = store, assets, vision, tags, governance
        self.feedback = ReviewFeedback(tags)

    def validate(self, tx, aid, profiles):
        self.tags.available()
        require(
            1 <= len(profiles) <= 2 and len(set(profiles)) == len(profiles), "VALIDATION_ERROR", status=422
        )
        asset = self.assets.detail(tx, aid)
        for pid in profiles:
            self.tags.profile(tx, pid)
        return asset

    def candidates(self, tx, aid, profiles, version=1):
        asset = self.validate(tx, aid, profiles)
        history = self.g.history(tx, aid)
        stacks, revisions = self.g.folded(history)
        result = []
        all_events = self.g.history(tx, aid, all_scopes=True) if version == 2 else history
        pointer = self.tags.sources.pointer(tx)
        for pid in profiles:
            profile = self.tags.profile(tx, pid)
            sid = profile["model_source_id"]
            source_stacks, source_revs = self.g.folded(scoped_events(all_events, "SOURCE:" + sid))
            published = {"source_id": sid, "profile_id": pid} in pointer["members"]
            m = self.vision.manifest(tx, profile["fingerprint"])
            vocabulary = self.tags.vocabulary(tx, profile["vocabulary_version"])
            assignments = self.tags.assignment_view(tx, pid, aid)
            row = self.vision.cached(tx, asset["sha256"], profile["fingerprint"])
            base = dict(
                profile_id=pid,
                model_name=m["tagger_id"],
                fingerprint=profile["fingerprint"],
                policy_checksum=profile["checksum"],
                policy=profile["policy"],
                candidates=[],
                conflicts=[],
                coverage=assignments[0]["state"] if assignments else "UNPROCESSED",
            )
            if version == 2:
                base.update(
                    source_id=sid,
                    context_kind="PUBLISHED" if published else "DRAFT",
                    expected_source_set_id=pointer["source_set_id"] if published else None,
                )
            require(
                not (assignments and assignments[0]["state"] == "READY") or row is not None,
                "TAG_ARTIFACT_INVALID",
            )
            if self.tags.sources.get(tx, profile["model_source_id"])["state"] != "AVAILABLE":
                base["coverage"] = "SOURCE_UNAVAILABLE"
                result.append(base)
                continue
            if row and (
                assignments
                and assignments[0]["state"] == "READY"
                or profile.get("active_in_source_set", profile["active"])
            ):
                out = self.vision.validated_output(tx, row, asset, profile["fingerprint"])
                frozen = dict(
                    profile=profile,
                    model=m,
                    vocabulary=vocabulary,
                    assets=[asset],
                    assignments=assignments,
                    corrections=[],
                    concepts=[],
                    prediction_revision=self.store.revision(tx, "prediction"),
                )
                compiled = self.g.compile(frozen, {aid: (row, out["scores"])})["assets"][aid]
                for label in compiled["predicted"]:
                    target = (
                        {"concept_id": label["concept_id"]}
                        if label["concept_id"]
                        else {
                            "namespace": vocabulary["namespace"],
                            "raw_category": label["category"],
                            "raw_tag": label["raw_tag"],
                        }
                    )
                    key = self.g.target(tx, target)
                    stack = stacks.get((aid, key, "suppression"), [])
                    base["candidates"].append(
                        {
                            **label,
                            "target_key": json.loads(key),
                            "target_revision": revisions.get((aid, key), 0),
                            "suppression_event_id": stack[-1]["event_id"] if stack else None,
                        }
                    )
                    if version == 2:
                        stack = source_stacks.get((aid, key, "suppression"), [])
                        raw_key = self.g.target(
                            tx,
                            {
                                "namespace": vocabulary["namespace"],
                                "raw_category": label["category"],
                                "raw_tag": label["raw_tag"],
                            },
                        )
                        blockers = [
                            s[-1]
                            for a, target, lane, s in effect_stacks(self.g, all_events, sid)
                            if a == aid and lane == "suppression" and target in {key, raw_key} and s
                        ]
                        base["candidates"][-1].update(
                            target_revision=source_revs.get((aid, key), 0),
                            suppression_event_id=stack[-1]["event_id"] if stack else None,
                            global_target_revision=revisions.get((aid, key), 0),
                            global_suppression_event_id=(stacks.get((aid, key, "suppression")) or [{}])[
                                -1
                            ].get("event_id"),
                            suppression_scopes=sorted(
                                {
                                    e.get(
                                        "scope",
                                        "GLOBAL"
                                        if "concept_id" in json.loads(e["target_key"])
                                        else "LEGACY_NAMESPACE",
                                    )
                                    for e in blockers
                                }
                            ),
                        )
                base["candidates"].sort(key=lambda r: (-r["score"], r["label_id"]))
                base["coverage"] = "READY"
                base["conflicts"] = compiled["conflict_raw"]
            result.append(base)
        extra = {}
        if version == 2:
            selected = [
                {"source_id": self.tags.profile(tx, pid)["model_source_id"], "profile_id": pid}
                for pid in profiles
            ]
            extra = dict(
                review_context_version=2,
                source_ids=[m["source_id"] for m in selected],
                source_set_id=pointer["source_set_id"]
                if sorted(selected, key=lambda m: m["source_id"]) == pointer["members"]
                else None,
            )
        return {
            **extra,
            "asset": asset,
            "models": result,
            "active_profile_id": self.tags.sources.pointer(tx)["legacy"]["profile_id"],
            "taxonomy_revision": self.store.revision(tx, "taxonomy"),
        }

    def create_feedback(self, tx, data):
        self.validate(tx, data["asset_id"], data["profile_ids"])
        if data.get("review_context_version", 1) == 2:
            sources = [self.tags.profile(tx, pid)["model_source_id"] for pid in data["profile_ids"]]
            require(data.get("source_ids") == sources, "SOURCE_CONTEXT_CHANGED")
            if data.get("source_set_id"):
                members = self.tags.sources.definition(tx, data["source_set_id"])["members"]
                require(
                    sorted(zip(sources, data["profile_ids"]))
                    == sorted((m["source_id"], m["profile_id"]) for m in members),
                    "SOURCE_CONTEXT_CHANGED",
                )
        else:
            require(
                data.get("source_ids") is None and data.get("source_set_id") is None,
                "VALIDATION_ERROR",
                status=422,
            )
        return self.feedback.create(tx, data)
