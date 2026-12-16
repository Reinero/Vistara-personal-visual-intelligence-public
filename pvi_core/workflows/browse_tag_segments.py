"""Reusable offset-independent masks for sealed source blocks."""

import json
from collections import OrderedDict, defaultdict
from sys import getsizeof
from unicodedata import normalize

from pvi_core.kernel.tag_types import require
from pvi_core.taxonomy.candidate_counts import CandidateCounts
from pvi_core.taxonomy.compact_masks import CompactMasks, posting_bits
from pvi_core.taxonomy.multi_source_query import prepare

MASK_FIELDS = ("raw", "concept", "suppressed", "conflicts_raw", "conflicts_concept")
COVERAGE = ("ready", "failed", "unsupported")
CACHE_BYTES = 64 * 1024**2


class SegmentedPostings:
    def __init__(self):
        self.parts = defaultdict(list)

    def append(self, postings, offset):
        # Segments are sealed. Keep just the local mask (or sparse positions)
        # and its offset, not a reference to every source dictionary. One
        # flat list per key avoids millions of GC-tracked pairs in large sets.
        for key, value in postings.entries.items():
            parts = self.parts[key]
            parts.append(offset)
            parts.append(value)

    @staticmethod
    def _pairs(parts):
        it = iter(parts)
        return zip(it, it, strict=True)

    def get(self, key, default=0):
        if key not in self.parts:
            return default
        mask = 0
        for offset, value in self._pairs(self.parts[key]):
            mask |= posting_bits(value) << offset
        return mask

    def items(self):
        return ((key, self.get(key)) for key in self.parts)

    def groups(self):
        return ((key, offset, value)
                for key, parts in self.parts.items() for offset, value in self._pairs(parts))


class SegmentMasks:
    def __init__(self):
        self.revision = None
        self.cache = OrderedDict()
        self.bytes = 0

    def assemble(self, index, segments, total, revision):
        if self.revision != revision:
            self.cache.clear()
            self.bytes = 0
            self.revision = revision
        view = index.view
        sources = list(view["source_views"])
        base = CandidateCounts.from_batches(view, 0, ())
        base.total = total
        base.universe = (1 << total) - 1
        index.positions = {}
        index.observed = defaultdict(SegmentedPostings)
        index.base = base
        base.facts = SegmentedPostings()
        for source in base.sources:
            source.update({field: SegmentedPostings() for field in MASK_FIELDS})
        offset = 0
        index.built_segments = 0
        index.reused_segments = 0

        for cid, load in segments():
            cached = self.cache.get(cid)
            if cached is None:
                segment = self.build(prepare(load(), sources, {"support": "ANY"}), sources)
                weight = self.weight(segment)
                while self.cache and self.bytes + weight > CACHE_BYTES:
                    _, (_, discarded) = self.cache.popitem(last=False)
                    self.bytes -= discarded
                if weight <= CACHE_BYTES:
                    self.cache[cid] = (segment, weight)
                    self.bytes += weight
                index.built_segments += 1
            else:
                segment, _ = cached
                self.cache.move_to_end(cid)
                index.reused_segments += 1
            ids, facts, bands, observed = segment
            for aid in ids:
                require(aid not in index.positions, "TAG_ARTIFACT_INVALID")
                index.positions[aid] = len(index.positions)
            base.facts.append(facts, offset)
            for target, (fields, coverage) in zip(base.sources, bands, strict=True):
                for field, positions in fields.items():
                    target[field].append(positions, offset)
                for state, bits in coverage.items():
                    target[state] |= bits << offset
            for tag, masks in observed.items():
                index.observed[tag].append(masks, offset)
            offset += len(ids)
        require(offset == total, "TAG_ARTIFACT_INVALID")
        index.observed = dict(index.observed)

    @staticmethod
    def build(view, sources):
        ordered = tuple(view["assets"])
        facts = CompactMasks()
        bands = [
            ({field: CompactMasks() for field in MASK_FIELDS},
             {state: bytearray((len(ordered) + 7) // 8) for state in COVERAGE})
            for _ in sources
        ]
        observed = defaultdict(CompactMasks)
        for position, aid in enumerate(ordered):
            for key in view["assets"][aid].get("confirmed", ()):
                if concept := json.loads(key).get("concept_id"):
                    facts.add(concept, position)
            for sid, (fields, states) in zip(sources, bands, strict=True):
                row = view["source_views"][sid]["assets"][aid]
                CandidateCounts._add_source_row(fields, states, position, row)
                for tag in row.get("predicted", ()):
                    key = (normalize("NFC", tag["raw_tag"]), tag["category"], tag["concept_id"] or "")
                    observed[key].add(sid, position)
        facts.compact()
        for fields, _ in bands:
            for postings in fields.values():
                postings.compact()
        for postings in observed.values():
            postings.compact()
        return ordered, facts, [(fields, {s: int.from_bytes(bits, "little") for s, bits in states.items()})
                                for fields, states in bands], observed

    @staticmethod
    def weight(segment):
        ids, facts, bands, observed = segment
        masks = [facts, *(field for fields, _ in bands for field in fields.values()), *observed.values()]
        return (1024 + sum(getsizeof(aid) for aid in ids)
                + sum(192 + sum(getsizeof(k) + getsizeof(v) for k, v in m.entries.items()) for m in masks))
