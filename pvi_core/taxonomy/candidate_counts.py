"""Exact per-atom counts using request-local bit sets, not per-candidate corpus rescans."""

import json
import time
import unicodedata

from pvi_core.kernel.tag_types import canonical, require
from pvi_core.taxonomy.compact_masks import CompactMasks


class CandidateCounts:
    def __init__(self, data, assets, deadline=None, budget_code="CANDIDATE_QUERY_BUDGET_EXCEEDED"):
        self._build(data, len(assets), ((data, assets),), deadline, budget_code)

    @classmethod
    def from_batches(cls, header, total, batches):
        index = cls.__new__(cls)
        index._build(header, total, batches, None, "CANDIDATE_QUERY_BUDGET_EXCEEDED")
        return index

    def _build(self, data, total, batches, deadline, budget_code):
        self.total = total
        self.universe = (1 << self.total) - 1
        self.data = {"prediction_scope": data["prediction_scope"]}
        self.memo = {}
        self.concepts = {c["slug"]: c["concept_id"] for c in data["concepts"]}
        self.facts = CompactMasks()
        self.sources = []
        hidden = bytearray((total + 7) // 8)
        coverage = []
        for source in data["source_views"].values():
            record = dict(
                raw=CompactMasks(),
                concept=CompactMasks(),
                suppressed=CompactMasks(),
                conflicts_raw=CompactMasks(),
                conflicts_concept=CompactMasks(),
                ready=0,
                raw_labels={},
                concept_labels={},
            )
            mapping = source["vocabulary"]["mappings"]
            enabled = source["profile"]["policy"]["enabled_categories"]
            for label in source["labels"]:
                raw = unicodedata.normalize("NFC", label["name"])
                cid = mapping.get(label["label_id"])
                key = canonical(
                    dict(
                        namespace=source["namespace"],
                        raw_category=unicodedata.normalize("NFC", label["category"]),
                        raw_tag=raw,
                    )
                )
                item = (key, canonical({"concept_id": cid}) if cid else None, label["category"] in enabled)
                record["raw_labels"].setdefault(raw, []).append(item)
                if cid:
                    record["concept_labels"].setdefault(cid, []).append(item)
            self.sources.append(record)
            coverage.append({state: bytearray(len(hidden)) for state in ("ready", "failed", "unsupported")})
        offset = 0
        for batch, assets in batches:
            rows = [batch["source_views"][sid]["assets"] for sid in data["source_views"]]
            for i, asset in enumerate(assets, start=offset):
                require(i < total, "TAG_ARTIFACT_INVALID")
                if deadline is not None and i % 128 == 0:
                    require(time.monotonic() < deadline, budget_code)
                aid = asset["asset_id"]
                if asset.get("hidden"):
                    hidden[i // 8] |= 1 << (i % 8)
                for target in batch["assets"].get(aid, {}).get("confirmed", []):
                    cid = json.loads(target).get("concept_id")
                    if cid:
                        self.facts.add(cid, i)
                for source_rows, record, states in zip(rows, self.sources, coverage, strict=True):
                    self._add_source_row(record, states, i, source_rows.get(aid, {}))
            offset += len(assets)
        require(offset == total, "TAG_ARTIFACT_INVALID")
        self.hidden = int.from_bytes(hidden, "little")
        self.facts.compact()
        for record, states in zip(self.sources, coverage, strict=True):
            record.update({state: int.from_bytes(bits, "little") for state, bits in states.items()})
            for field in ("raw", "concept", "suppressed", "conflicts_raw", "conflicts_concept"):
                record[field].compact()

    @staticmethod
    def _add_source_row(record, states, position, row):
        if row.get("ready"):
            states["ready"][position // 8] |= 1 << (position % 8)
        elif (state := row.get("coverage_state")) in ("FAILED", "UNSUPPORTED"):
            states[state.lower()][position // 8] |= 1 << (position % 8)
        for tag in row.get("predicted", []):
            raw = unicodedata.normalize("NFC", tag["raw_tag"])
            record["raw"].add(raw, position)
            if cid := tag["concept_id"]:
                record["concept"].add(cid, position)
        for field, values in (
            ("suppressed", row.get("suppressed", [])),
            ("conflicts_raw", row.get("conflict_raw", [])),
            ("conflicts_concept", row.get("conflict_concepts", [])),
        ):
            for value in values:
                record[field].add(value, position)

    def count(self, field, value, scope):
        true, false, confirmed = self.masks(field, value, scope)
        return true.bit_count(), confirmed.bit_count(), self.total - (true | false).bit_count()

    def count_visible(self, field, value, scope, visible, total):
        """Count against a live visibility mask without retaining combined masks."""
        true, false, _ = self._masks(field, value, scope)
        return (true & visible).bit_count(), total - ((true | false) & visible).bit_count()

    def expression(self, node, scope):
        if node is None:
            return self.universe, 0
        if node["kind"] == "predicate":
            true, false, _ = self.masks(node["field"], node["value"], scope)
            return true, false
        if node["kind"] == "not":
            true, false = self.expression(node["child"], scope)
            return false, true
        conjunction = node["op"] == "AND"
        true, false = (self.universe, 0) if conjunction else (0, self.universe)
        for child in node["children"]:
            t, f = self.expression(child, scope)
            true = true & t if conjunction else true | t
            false = false | f if conjunction else false & f
        return true, false

    def masks(self, field, value, scope):
        key = (field, value, scope)
        if key not in self.memo:
            self.memo[key] = self._masks(field, value, scope)
        return self.memo[key]

    def _masks(self, field, value, scope):
        if field == "user":
            true = self.hidden if value == "hidden" else 0
            return true, self.universe ^ true, true if scope != "PREDICTED" else 0
        raw = field == "raw_tag"
        identity = value if raw else self.concepts.get(value)
        confirmed = 0 if raw else self.facts.get(identity, 0)
        if scope == "CONFIRMED":
            return confirmed, self.universe ^ confirmed, confirmed
        all_support = self.data["prediction_scope"]["support"] == "ALL"
        true = self.universe if all_support else 0
        false = 0 if all_support else self.universe
        for source in self.sources:
            positive = source["raw" if raw else "concept"].get(identity, 0)
            conflict = source["conflicts_raw" if raw else "conflicts_concept"].get(identity, 0)
            labels = source["raw_labels" if raw else "concept_labels"].get(identity, [])
            negative = self.universe if labels else 0
            for target, concept_key, enabled in labels:
                suppressed = source["suppressed"].get(target, 0) | source["suppressed"].get(concept_key, 0)
                negative &= suppressed | ((source["ready"] & ~conflict) if enabled else 0)
            if not raw:
                negative |= source["suppressed"].get(canonical({"concept_id": identity}), 0)
            negative &= ~positive
            if all_support:
                true &= positive
                false |= negative
            else:
                true |= positive
                false &= negative
        if scope == "EFFECTIVE":
            true |= confirmed
            false &= ~confirmed
        return true, false, confirmed if scope == "EFFECTIVE" else 0
