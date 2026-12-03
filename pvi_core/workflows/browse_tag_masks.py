"""Rebuildable, process-local masks for the published Home tag index."""

import sqlite3
from array import array
from collections import defaultdict
from copy import copy
from hashlib import file_digest
from threading import Lock
from unicodedata import normalize

from sqlalchemy import text

from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link
from pvi_core.taxonomy.candidate_counts import CandidateCounts
from pvi_core.taxonomy.compact_masks import CompactMasks
from pvi_core.taxonomy.multi_source_query import prepare
from pvi_core.taxonomy.tag_index_storage import read_postings, reference
from pvi_core.workflows.browse_tag_segments import SegmentedPostings, SegmentMasks

MAX_SORT_POSTINGS = 4_000_000

VISIBLE_IDS = """SELECT a.asset_id FROM assets a JOIN asset_visibility v USING(asset_id)
WHERE v.hidden=0 AND a.retired_at IS NULL AND EXISTS (
    SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
    WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1 AND l.retired_at IS NULL
)"""
_LOCK = Lock()


class PublishedMasks:
    def __init__(self, projection, packed=None, *, segments=None, integrity=None):
        data = projection["data"]
        sources = list(data["source_views"])
        prediction = {"support": "ANY"}
        self.view = prepare(data, sources, prediction)
        self.scope_masks = {}
        self._label_masks = None
        self._label_lock = Lock()
        self._order_lock = Lock()
        self._label_order = None
        if segments is not None:
            segments.assemble(self, projection["asset_segments"], projection["asset_count"], integrity)
            return
        if packed is not None:
            self.positions, self.base, self.observed = read_postings(
                packed, projection["projection_id"], self.view, projection["asset_count"]
            )
            return
        self.positions = {}
        masks = defaultdict(CompactMasks)

        def collect():
            for view, ids in batches:
                for aid in ids:
                    position = len(self.positions)
                    self.positions[aid] = position
                    for sid, source in view["source_views"].items():
                        for tag in source["assets"].get(aid, {}).get("predicted", ()):
                            key = (normalize("NFC", tag["raw_tag"]), tag["category"], tag["concept_id"] or "")
                            masks[key].add(sid, position)
                yield view, [{"asset_id": aid} for aid in ids]

        if iterate := projection.get("asset_batches"):
            total = projection["asset_count"]
            batches = ((prepare(batch, sources, prediction), batch["assets"]) for batch in iterate())
        else:
            universe = set(self.view["assets"])
            for source in self.view["source_views"].values():
                universe.update(source["assets"])
            total = len(universe)
            batches = ((self.view, sorted(universe)),)
        self.base = CandidateCounts.from_batches(self.view, total, collect())
        for mask in masks.values():
            mask.compact()
        self.observed = dict(masks)

    def coverage(self, asset_id):
        position = self.positions.get(asset_id)
        bit = 1 << position if position is not None else 0
        return {
            sid: "READY" if source["ready"] & bit else "UNKNOWN"
            for sid, source in zip(self.view["source_views"], self.base.sources, strict=True)
        }

    def scoped(self, prediction, ids):
        key = (prediction["support"] if prediction is not None else None, tuple(ids))
        with _LOCK:
            if key not in self.scope_masks:
                scoped = copy(self.base)
                scoped.data = {"prediction_scope": prediction}
                by_source = dict(zip(self.view["source_views"], self.base.sources, strict=True))
                scoped.sources = [by_source[sid] for sid in ids]
                scoped.memo = {}
                self.scope_masks[key] = scoped
            return self.scope_masks[key]

    def label_presence(self, prediction, ids, scope):
        with self._label_lock:
            if self._label_masks is None:
                def union(postings):
                    mask = 0
                    for _, bits in postings.items():
                        mask |= bits
                    return mask

                self._label_masks = union(self.base.facts), {
                    sid: union(source["raw"])
                    for sid, source in zip(self.view["source_views"], self.base.sources, strict=True)
                }
            confirmed, sources = self._label_masks
        if ids and prediction["support"] == "ALL":
            predicted = self.base.universe
            for sid in ids:
                predicted &= sources[sid]
        else:
            predicted = 0
            for sid in ids:
                predicted |= sources[sid]
        return predicted | (0 if scope == "PREDICTED" else confirmed)

    def label_order_keys(self, ids):
        """Reuse compact per-image lexicographic ranks within one published generation."""
        key = tuple(ids)
        with self._order_lock:
            if self._label_order is None or self._label_order[0] != key:
                self._label_order = key, self._build_label_order(ids)
            return self._label_order[1]

    def _build_label_order(self, ids):
        lanes = {sid: source["raw"] for sid, source in
                 zip(self.view["source_views"], self.base.sources, strict=True)}
        by_label = defaultdict(list)
        total = 0
        for sid in ids:
            lane = lanes[sid]
            groups = (lane.groups() if isinstance(lane, SegmentedPostings)
                      else ((label, 0, postings) for label, postings in lane.entries.items()))
            for label, offset, postings in groups:
                total += postings.bit_count() if isinstance(postings, int) else len(postings)
                if total > MAX_SORT_POSTINGS:
                    return None
                by_label[label.casefold()].append((offset, postings))

        def positions(postings):
            if not isinstance(postings, int):
                yield from postings
                return
            for byte_position, bits in enumerate(postings.to_bytes((postings.bit_length() + 7) // 8, "little")):
                while bits:
                    bit = bits & -bits
                    yield byte_position * 8 + bit.bit_length() - 1
                    bits ^= bit

        keys = {}
        for label in sorted(by_label):
            for offset, postings in by_label[label]:
                for position in positions(postings):
                    sequence = keys.setdefault(offset + position, [])
                    if not sequence or sequence[-1] != label:
                        sequence.append(label)
        distinct = sorted({tuple(sequence) for sequence in keys.values()})
        rank = {sequence: i for i, sequence in enumerate(distinct, start=1)}
        ordered = array("I", [0]) * self.base.total
        for position, sequence in keys.items():
            ordered[position] = rank[tuple(sequence)]
        return ordered

    def visible(self, tx):
        bits = bytearray((len(self.positions) + 7) // 8)
        total = 0
        for aid in tx.connection.execute(text(VISIBLE_IDS)).scalars():
            total += 1
            pos = self.positions.get(aid)
            if pos is not None:
                bits[pos // 8] |= 1 << (pos % 8)
        return int.from_bytes(bits, "little"), total


def published_index(owner, tx, projection):
    key = (projection["projection_id"], projection["checksum"], owner.repo.read_integrity(tx))
    with _LOCK:
        saved = getattr(owner, "_home_tag_index", None)
        if saved and saved[0] == key:
            return saved[1]
        packed = reference(projection["projection_id"], projection.get("postings"))
        if packed is not None:
            relative, digest = packed
            path = owner.store.path.parent.parent / relative
            try:
                if not has_link(path) and path.is_file():
                    with path.open("rb") as stream:
                        valid = file_digest(stream, "sha256").hexdigest() == digest
                    if valid:
                        index = PublishedMasks(projection, packed=path)
                        owner._home_tag_index = (key, index)
                        return index
            except (OSError, sqlite3.DatabaseError, TypeError, ValueError, KeyError, PVIError):
                pass  # The authoritative verified chunks remain readable.
        if projection.get("asset_segments"):
            if not hasattr(owner, "_home_tag_segments"):
                owner._home_tag_segments = SegmentMasks()
            index = PublishedMasks(projection, segments=owner._home_tag_segments, integrity=key[2])
        else:
            index = PublishedMasks(projection)
        owner._home_tag_index = (key, index)
        return index


def published_masks(c, tx, projection):
    owner = c.tag_governance
    index = published_index(owner, tx, projection)
    revision = c.store.revision(tx, "sidebar_visible")
    with _LOCK:
        saved = getattr(owner, "_home_tag_masks", None)
        if saved and saved[0] is index and saved[1] == revision:
            return index, saved[2]
        visible = index.visible(tx)
        owner._home_tag_masks = (index, revision, visible)
        return index, visible
