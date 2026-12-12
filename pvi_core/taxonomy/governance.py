"""Taxonomy-owned concepts, correction history and immutable projections."""

import json
import re
import unicodedata
from uuid import NAMESPACE_URL, uuid5

from pvi_core.kernel.correction_events import validate_ledger
from pvi_core.kernel.tag_types import canonical, checked, checksum, require
from pvi_core.kernel.types import now, uid
from pvi_core.taxonomy.query_language import evaluate, normalize_with_alias_context, parse, serialize
from pvi_core.taxonomy.source_corrections import (
    LEGACY_FIELDS,
    SourceCorrections,
    effect_stacks,
    scoped_events,
)
from pvi_core.taxonomy.user_aliases import UserTagAliases


class TagGovernance:
    def __init__(self, taxonomy):
        self.tags = taxonomy
        self.repo = taxonomy.repo
        self.store = taxonomy.store
        self.source_corrections = SourceCorrections(self)
        self.user_aliases = UserTagAliases(self)

    def available(self):
        self.tags.available()

    def active(self, tx):
        return self.tags.sources.active(tx)

    def concepts(self, tx):
        self.available()
        return [
            {k: v for k, v in r.items() if k != "aliases_json"} | {"aliases": json.loads(r["aliases_json"])}
            for r in self.repo.rows(tx, "tag_concepts")
        ]

    def concept(self, tx, cid):
        rows = [r for r in self.concepts(tx) if r["concept_id"] == cid]
        require(rows, "UNKNOWN_CONCEPT", status=400)
        return rows[0]

    def create_concept(self, tx, data):
        self.available()
        cid = uid()
        slug = data.get("slug") or "c_" + cid.replace("-", "")
        require(re.fullmatch("[a-z0-9_]{1,128}", slug), "INVALID_SLUG", status=422)
        require(not self.repo.rows(tx, "tag_concepts", slug=slug), "SLUG_CONFLICT")
        row = {
            "concept_id": cid,
            "slug": slug,
            "display_name": unicodedata.normalize("NFC", data["canonical_name"]),
            "type": data["type"],
            "aliases_json": canonical(sorted({unicodedata.normalize("NFC", v) for v in data["aliases"]})),
            "created_at": now(),
        }
        self.repo.insert(tx, "tag_concepts", row)
        self.store.bump(tx, "taxonomy")
        self.store.audit(tx, "tags.concept.create", cid, {"slug": slug})
        return self.concept(tx, cid)

    def target(self, tx, data):
        require(isinstance(data, dict), "INVALID_CORRECTION_TARGET", status=422)
        if set(data) == {"concept_id"}:
            self.concept(tx, data["concept_id"])
            return canonical(data)
        require(
            set(data) == {"namespace", "raw_category", "raw_tag"}
            and all(isinstance(v, str) and 0 < len(v) <= 512 for v in data.values()),
            "INVALID_CORRECTION_TARGET",
            status=422,
        )
        require(
            any(
                unicodedata.normalize("NFC", v["namespace"])
                == unicodedata.normalize("NFC", data["namespace"])
                for v in self.tags.vocabularies(tx)
            ),
            "INVALID_CORRECTION_TARGET",
            status=422,
        )
        return canonical({k: unicodedata.normalize("NFC", v) for k, v in data.items()})

    def history(self, tx, aid=None, all_scopes=False):
        self.available()
        rows = self.repo.rows(tx, "tag_correction_events", **({"asset_id": aid} if aid else {}))
        validate_ledger(rows)
        rows = sorted(
            rows, key=lambda r: (r["asset_id"], r["target_key"], r.get("scope_key", ""), r["revision"])
        )
        return (
            rows
            if all_scopes
            else [
                {k: v for k, v in r.items() if k in LEGACY_FIELDS} for r in rows if r.get("scope") != "SOURCE"
            ]
        )

    @staticmethod
    def folded(events):
        stacks = {}
        revisions = {}
        for e in events:
            key = (e["asset_id"], e["target_key"])
            revisions[key] = e["revision"]
            lane = (*key, e["lane"])
            stack = stacks.setdefault(lane, [])
            if e["action"] == "RETRACT":
                require(stack and stack[-1]["event_id"] == e["target_event_id"], "CORRECTION_HISTORY_INVALID")
                stack.pop()
            else:
                stack.append(e)
        return stacks, revisions

    def correct(self, tx, data):
        self.available()
        target = self.target(tx, data["target_key"])
        aid = data["asset_id"]
        events = self.history(tx, aid)
        stacks, revisions = self.folded(events)
        revision = revisions.get((aid, target), 0)
        require(revision == data["expected_target_revision"], "CORRECTION_REVISION_CONFLICT")
        action = data["action"]
        parent = data.get("target_event_id")
        if action == "RETRACT":
            prior = next((e for e in events if e["event_id"] == parent and e["target_key"] == target), None)
            require(prior is not None, "CORRECTION_NOT_CURRENT")
            lane = prior["lane"]
            stack = stacks.get((aid, target, lane), [])
            require(stack and stack[-1]["event_id"] == parent, "CORRECTION_NOT_CURRENT")
        else:
            require(parent is None, "INVALID_CORRECTION_TARGET", status=422)
            lane = "confirmed" if action == "ADD_CONFIRMED" else "suppression"
            if lane == "confirmed":
                require(set(data["target_key"]) == {"concept_id"}, "INVALID_CORRECTION_TARGET", status=422)
        row = {
            "event_id": uid(),
            "asset_id": aid,
            "target_key": target,
            "action": action,
            "lane": lane,
            "target_event_id": parent,
            "revision": revision + 1,
            "reason": data.get("reason", ""),
            "created_at": now(),
        }
        scope = "GLOBAL" if set(data["target_key"]) == {"concept_id"} else "LEGACY_NAMESPACE"
        self.repo.insert(tx, "tag_correction_events", row | {"scope": scope, "scope_key": scope})
        self.store.bump(tx, "taxonomy")
        self.store.audit(tx, "tags.correct", row["event_id"], {"asset_id": aid, "action": action})
        return row | {"projection_status": "PENDING"}

    def settings(self, tx):
        row = self.repo.rows(tx, "tag_prediction_settings", singleton=1)[0]
        return {
            "revision": row["revision"],
            "auto_process_new": bool(row["auto_process_new"]),
            "expected_active_profile_id": row["profile_id"],
            "expected_active_source_set_id": row.get("source_set_id"),
            "library_scope": json.loads(row["scope_json"]),
        }

    def manual_scan_only(self, tx):
        current = self.settings(tx)
        if current["auto_process_new"]:
            self.repo.update(
                tx,
                "tag_prediction_settings",
                {"singleton": 1},
                {"auto_process_new": 0, "revision": current["revision"] + 1},
            )
            self.store.audit(tx, "tags.manual_scan", "project", {"auto_process_new": False})

    def set_settings(self, tx, data):
        self.available()
        row = self.settings(tx)
        active = self.active(tx)
        require(row["revision"] == data["expected_revision"], "SETTINGS_REVISION_CONFLICT")
        require(active["profile_id"] == data["expected_active_profile_id"], "PROFILE_ACTIVATION_CONFLICT")
        require(not data["auto_process_new"] or active["profile_id"] is not None, "PROFILE_NOT_ACTIVE")
        self.repo.update(
            tx,
            "tag_prediction_settings",
            {"singleton": 1},
            {
                "revision": row["revision"] + 1,
                "profile_id": active["profile_id"],
                "scope_json": canonical(data["library_scope"]),
                "auto_process_new": int(data["auto_process_new"]),
                "baseline_json": canonical(data.get("baseline", [])),
            },
        )
        return self.settings(tx)

    def projection_status(self, tx):
        active = self.active(tx)
        header = self.repo.projection_header(tx, active["projection_id"]) if active["projection_id"] else None
        current = bool(
            self.tags.enabled
            and header
            and header["taxonomy_revision"] == self.store.revision(tx, "taxonomy")
        )
        return {
            **active,
            "current": current,
            "reason_code": None
            if current
            else "TAG_PROJECTION_PENDING"
            if self.tags.enabled
            else "CAPABILITY_DISABLED",
            "taxonomy_revision": self.store.revision(tx, "taxonomy"),
            "prediction_revision": self.store.revision(tx, "prediction"),
            "projection_prediction_revision": header["prediction_revision"] if header else None,
        }

    def projection_integrity(self, tx, identity, *, paged=False):
        rows = self.repo.rows(tx, "tag_projections", projection_id=identity)
        require(rows, "TAG_ARTIFACT_INVALID", "活动标签投影缺失，请恢复备份", 503)
        row = rows[0]
        if row.get("format_version") == 3:
            if paged:
                reader = self.source_publications.paged_reader(tx, row)
                if reader is not None:
                    load, batches, count, postings, segments = reader
                    return row | {
                        "data": load(()), "load_assets": load, "asset_batches": batches, "asset_count": count,
                        "postings": postings, "asset_segments": segments,
                    }
            return row | {"data": self.source_publications.read(tx, row, None)}
        data = checked(row["data_json"], row["checksum"])
        require(
            data.get("format_version") == 1
            and data.get("projection_id") == row["projection_id"]
            and "profile_id" in data
            and data["profile_id"] == row["profile_id"]
            and data.get("prediction_revision") == row["prediction_revision"]
            and isinstance(data.get("assets"), dict)
            and isinstance(data.get("concepts"), list)
            and data.get("taxonomy_revision") == row["taxonomy_revision"],
            "TAG_ARTIFACT_INVALID",
        )
        return row | {"data": data}

    def projection(self, tx, required=True, *, paged=False):
        self.available()
        active = self.active(tx)
        if not active["projection_id"]:
            require(not required, "TAG_PROJECTION_PENDING", status=503)
            return None
        rows = self.repo.rows(tx, "tag_projections", projection_id=active["projection_id"])
        require(rows, "TAG_ARTIFACT_INVALID", "活动标签投影缺失，请重建或恢复备份", 503)
        row = rows[0]
        require(
            row["taxonomy_revision"] == self.store.revision(tx, "taxonomy"),
            "TAG_PROJECTION_PENDING",
            status=503,
        )
        require(row["profile_id"] == active["profile_id"], "TAG_ARTIFACT_INVALID")
        return self.projection_integrity(tx, active["projection_id"], paged=paged)

    def normalize(self, tx, text=None, expression=None):
        self.available()
        concepts = self.concepts(tx)
        by_id = {concept["concept_id"]: concept for concept in concepts}
        for row in self.user_aliases.rows(tx):
            by_id[row["concept_id"]]["aliases"].append(row["alias"])
        expr, refs, uses_aliases = normalize_with_alias_context(
            parse(text) if text is not None else expression,
            concepts,
            {r["name"]: r["raw_tag"] for r in self.user_aliases.raw_mappings(tx)},
        )
        active = self.tags.sources.pointer(tx)
        return {
            "expression": expr,
            "canonical_text": serialize(expr),
            "resolved_refs": refs,
            **({"tag_aliases_revision": self.store.revision(tx, "tag_aliases")} if uses_aliases else {}),
            "taxonomy_revision": self.store.revision(tx, "taxonomy"),
            "projection_version": active["projection_id"],
            "warnings": [],
        }

    @staticmethod
    def mode(version, scope):
        require(type(version) is int and version in {1, 2, 3}, "QUERY_SCHEMA_UNSUPPORTED", status=400)
        scope = scope or "CONFIRMED"
        require(
            scope in ({"CONFIRMED", "EFFECTIVE", "PREDICTED"} if version == 3 else {"CONFIRMED", "EFFECTIVE"})
            and (version != 1 or scope == "CONFIRMED"),
            "QUERY_VERSION_CONFLICT",
            status=422,
        )
        return scope

    @staticmethod
    def match_context(data):
        if "resolved_source_ids" in data:
            from pvi_core.taxonomy.multi_source_query import match_context

            return match_context(data)
        raw_targets = {}
        for label in data["labels"]:
            raw_targets.setdefault(unicodedata.normalize("NFC", label["name"]), set()).add(
                canonical(
                    {
                        "namespace": unicodedata.normalize("NFC", data["namespace"]),
                        "raw_category": unicodedata.normalize("NFC", label["category"]),
                        "raw_tag": unicodedata.normalize("NFC", label["name"]),
                    }
                )
            )
        return {
            "concepts": {
                c["slug"]: {**c, "key": canonical({"concept_id": c["concept_id"]})} for c in data["concepts"]
            },
            "raw_targets": raw_targets,
            "known_raw": set(data["known_raw"]),
            "known_concepts": set(data["known_concepts"]),
            "assets": {},
        }

    def match(self, data, asset, expression, scope, context=None):
        if "resolved_source_ids" in data:
            from pvi_core.taxonomy.multi_source_query import match

            return match(self, data, asset, expression, scope, context)
        context = context if context is not None else self.match_context(data)
        aid = asset["asset_id"]
        if aid not in context["assets"]:
            row = data["assets"].get(aid, {})
            context["assets"][aid] = {
                "ready": row.get("ready", False),
                "confirmed": set(row.get("confirmed", [])),
                "suppressed": set(row.get("suppressed", [])),
                "raw": {unicodedata.normalize("NFC", r["raw_tag"]) for r in row.get("predicted", [])},
                "concepts": {r["concept_id"] for r in row.get("predicted", []) if r["concept_id"]},
                "conflict_raw": set(row.get("conflict_raw", [])),
                "conflict_concepts": set(row.get("conflict_concepts", [])),
            }
        row = context["assets"][aid]

        def atom(field, value):
            if field == "user":
                return bool(asset.get("hidden")) if value == "hidden" else False
            concept = context["concepts"].get(value) if field != "raw_tag" else None
            key = concept["key"] if concept else None
            if scope != "PREDICTED" and key in row["confirmed"]:
                return True
            if scope == "CONFIRMED":
                return False
            if field == "raw_tag":
                if value in row["raw"]:
                    return True
                if context["raw_targets"].get(value, set()) & row["suppressed"]:
                    return False
                if value in row["conflict_raw"]:
                    return None
                known = value in context["known_raw"]
            else:
                cid = concept["concept_id"] if concept else None
                if cid in row["concepts"]:
                    return True
                if key in row["suppressed"]:
                    return False
                if cid in row["conflict_concepts"]:
                    return None
                known = cid in context["known_concepts"]
            return False if row["ready"] and known else None

        return evaluate(expression["root"], atom)

    def build_record(self, tx, bid):
        rows = self.repo.rows(tx, "tag_projection_builds", build_id=bid)
        require(rows, "NOT_FOUND", status=404)
        row = rows[0]
        checked(row["input_json"], row["checksum"])
        return row

    def add_build(self, tx, row):
        self.repo.insert(tx, "tag_projection_builds", row)

    def publish(self, tx, build, data):
        if getattr(self, "scope_build_guard", None):
            self.scope_build_guard(tx, build.get("job_id"))
        frozen = checked(build["input_json"], build["checksum"])
        active = self.active(tx)
        require(
            active["activation_revision"] == frozen["activation_revision"]
            and active["profile_id"] == frozen["previous_profile_id"],
            "PROFILE_ACTIVATION_CONFLICT",
        )
        require(self.store.revision(tx, "taxonomy") == frozen["taxonomy_revision"], "SUPERSEDED")
        if frozen["activate"]:
            require(self.store.revision(tx) == frozen["catalog_revision"], "SELECTION_STALE")
        version = uid()
        revision = self.store.bump(tx, "taxonomy")
        data = {**data, "projection_id": version, "taxonomy_revision": revision}
        # Materialize only qualified model observations, preserving raw output identity.
        for aid, value in data["assets"].items():
            for tag in value["predicted"]:
                existing = self.repo.rows(tx, "tag_raw_observations", observation_id=tag["observation_id"])
                observation = {
                    "observation_id": tag["observation_id"],
                    "asset_id": aid,
                    "import_batch_id": None,
                    "prediction_id": tag["prediction_id"],
                    "label_id": tag["label_id"],
                    "score": tag["score"],
                    "model_fingerprint": data["fingerprint"],
                    "raw_tag": tag["raw_tag"],
                    "raw_category": tag["category"],
                    "origin_kind": "MODEL",
                    "review_status": "UNREVIEWED",
                    "source_unknown": 0,
                    "observed_at": tag["observed_at"],
                }
                if existing:
                    require(existing[0] == observation, "TAG_ARTIFACT_INVALID")
                else:
                    self.repo.insert(tx, "tag_raw_observations", observation)
        self.repo.insert(
            tx,
            "tag_projections",
            {
                "projection_id": version,
                "profile_id": data["profile_id"],
                "taxonomy_revision": revision,
                "prediction_revision": frozen["prediction_revision"],
                "data_json": canonical(data),
                "checksum": checksum(data),
                "created_at": now(),
            },
        )
        changed = active["profile_id"] != data["profile_id"]
        self.tags.sources.publish_singleton(
            tx, data["profile_id"], version, active["activation_revision"] + int(frozen["activate"])
        )
        if changed:
            settings = self.settings(tx)
            self.repo.update(
                tx,
                "tag_prediction_settings",
                {"singleton": 1},
                {
                    "revision": settings["revision"] + 1,
                    "profile_id": data["profile_id"],
                    "source_set_id": self.tags.sources.pointer(tx)["source_set_id"],
                    "auto_process_new": 0,
                },
            )
        self.repo.update(
            tx, "tag_projection_builds", {"build_id": build["build_id"]}, {"projection_id": version}
        )
        self.store.audit(
            tx,
            "tags.projection.publish",
            version,
            {"profile_id": data["profile_id"], "build_id": build["build_id"]},
        )
        return version

    @staticmethod
    def compile(frozen, outputs, *, per_asset_budget=False, projection_budget=1_000_000):
        profile = frozen["profile"]
        manifest = frozen["model"]
        vocab = frozen["vocabulary"]
        labels = manifest["label_data"] if manifest else []
        mapping = vocab["mappings"] if vocab else {}
        policy = profile["policy"] if profile else None
        namespace = unicodedata.normalize("NFC", vocab["namespace"]) if vocab else ""
        stacks = effect_stacks(
            TagGovernance, frozen["corrections"], profile.get("model_source_id") if profile else None
        )
        source_stacks = (
            TagGovernance.folded(
                scoped_events(frozen["corrections"], "SOURCE:" + profile["model_source_id"])
            )[0]
            if profile and profile.get("model_source_id")
            else {}
        )
        assets = {
            a["asset_id"]: {
                "ready": False,
                "coverage_state": "UNPROCESSED",
                "confirmed_events": {},
                "predicted": [],
                "confirmed": [],
                "suppressed": [],
                "warnings": [],
                "conflict_raw": [],
                "conflict_concepts": [],
            }
            for a in frozen["assets"]
        }
        for assignment in frozen.get("assignments", []):
            if assignment["asset_id"] in assets:
                assets[assignment["asset_id"]]["coverage_state"] = (
                    assignment["state"] if assignment["state"] in {"FAILED", "UNSUPPORTED"} else "UNPROCESSED"
                )
        for aid, target, lane, stack in stacks:
            if aid in assets and stack:
                assets[aid]["confirmed" if lane == "confirmed" else "suppressed"].append(target)
                if lane == "confirmed":
                    assets[aid]["confirmed_events"][target] = [stack[-1]["event_id"]]
        # A raw suppression stays raw after remapping; never silently broaden it.
        remapped = {
            canonical(
                {
                    "namespace": namespace,
                    "raw_category": unicodedata.normalize("NFC", label["category"]),
                    "raw_tag": unicodedata.normalize("NFC", label["name"]),
                }
            ): mapping[label["label_id"]]
            for label in labels
            if label["label_id"] in mapping
        }
        for row in assets.values():
            row["warnings"] = [
                {
                    "code": "RAW_TARGET_REMAPPED",
                    "target_key": json.loads(target),
                    "concept_id": remapped[target],
                }
                for target in row["suppressed"]
                if target in remapped
            ]
        known = (
            [label for label in labels if label["category"] in policy["enabled_categories"]] if policy else []
        )
        known_ids = {label["label_id"] for label in known}
        projected_count = 0
        for aid, (record, scores) in outputs.items() if isinstance(outputs, dict) else outputs:
            if per_asset_budget:
                projected_count = 0
            row = assets[aid]
            row["ready"] = True
            eligible = {
                label["label_id"]: label
                for label, s in zip(labels, scores, strict=True)
                if label["label_id"] in known_ids and s >= policy["thresholds"][label["category"]]
            }
            values = {label["label_id"]: s for label, s in zip(labels, scores, strict=True)}
            removed = set()
            conflicts = set()
            for group in policy["mutual_exclusions"]:
                candidates = sorted((i for i in group if i in eligible), key=lambda i: (-values[i], i))
                if len(candidates) > 1:
                    difference = values[candidates[0]] - values[candidates[1]]
                    if difference > 0 and difference >= policy["margin"]:
                        removed.update(candidates[1:])
                    else:
                        removed.update(candidates)
                        conflicts.update(candidates)
            for lid in sorted(conflicts):
                label = eligible[lid]
                row["conflict_raw"].append(unicodedata.normalize("NFC", label["name"]))
                if lid in mapping:
                    row["conflict_concepts"].append(mapping[lid])
            for lid, label in eligible.items():
                if lid in removed:
                    continue
                cid = mapping.get(lid)
                target = (
                    canonical({"concept_id": cid})
                    if cid
                    else canonical(
                        {
                            "namespace": namespace,
                            "raw_category": unicodedata.normalize("NFC", label["category"]),
                            "raw_tag": unicodedata.normalize("NFC", label["name"]),
                        }
                    )
                )
                raw_target = canonical(
                    {
                        "namespace": namespace,
                        "raw_category": unicodedata.normalize("NFC", label["category"]),
                        "raw_tag": unicodedata.normalize("NFC", label["name"]),
                    }
                )
                if target in row["suppressed"] or source_stacks.get((aid, raw_target, "suppression")):
                    continue
                projected_count += 1
                require(projected_count <= projection_budget, "PROJECTION_BUDGET_EXCEEDED", status=413)
                row["predicted"].append(
                    {
                        "label_id": lid,
                        "raw_tag": label["name"],
                        "category": label["category"],
                        "concept_id": cid,
                        "score": values[lid],
                        "prediction_id": record["prediction_id"],
                        "observation_id": str(
                            uuid5(NAMESPACE_URL, "pvi:model:" + record["prediction_id"] + ":" + lid)
                        ),
                        "observed_at": record["created_at"],
                    }
                )
        return {
            "format_version": 1,
            "profile_id": profile["profile_id"] if profile else None,
            "fingerprint": profile["fingerprint"] if profile else None,
            "policy_checksum": profile["checksum"] if profile else None,
            "namespace": namespace,
            "labels": labels,
            "known_raw": sorted({unicodedata.normalize("NFC", label["name"]) for label in known}),
            "known_concepts": sorted(
                {mapping[label["label_id"]] for label in known if label["label_id"] in mapping}
            ),
            "concepts": frozen["concepts"],
            "assets": assets,
            "prediction_revision": frozen["prediction_revision"],
        }

    def auto_baseline(self, tx):
        return set(json.loads(self.repo.rows(tx, "tag_prediction_settings", singleton=1)[0]["baseline_json"]))

    def builds_for_checksum(self, tx, digest):
        return self.repo.rows(tx, "tag_projection_builds", checksum=digest)

    def bind_build_job(self, tx, bid, jid):
        self.repo.update(tx, "tag_projection_builds", {"build_id": bid}, {"job_id": jid})

    def set_source_settings(self, tx, data, baseline):
        self.available()
        pointer = self.tags.sources.pointer(tx)
        current = self.settings(tx)
        require(current["revision"] == data["expected_revision"], "SETTINGS_REVISION_CONFLICT")
        require(pointer["source_set_id"] == data["expected_active_source_set_id"], "SOURCE_SET_CONFLICT")
        self.repo.update(
            tx,
            "tag_prediction_settings",
            {"singleton": 1},
            dict(
                revision=current["revision"] + 1,
                profile_id=pointer["legacy"]["profile_id"],
                source_set_id=pointer["source_set_id"],
                auto_process_new=int(data["auto_process_new"]),
                scope_json=canonical(data["library_scope"]),
                baseline_json=canonical(sorted(baseline)),
            ),
        )
        return self.settings(tx)
