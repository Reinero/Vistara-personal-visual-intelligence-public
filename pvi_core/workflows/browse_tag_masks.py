"""Rebuildable, process-local masks for the published Home tag index."""

import sqlite3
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

VISIBLE_IDS = """SELECT a.asset_id FROM assets a JOIN asset_visibility v USING(asset_id)
WHERE v.hidden=0 AND a.retired_at IS NULL AND EXISTS (
    SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
    WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1 AND l.retired_at IS NULL
)"""
_LOCK = Lock()


class PublishedMasks:
    def __init__(self, projection, packed=None):
        data = projection["data"]
        sources = list(data["source_views"])
        prediction = {"support": "ANY"}
        self.view = prepare(data, sources, prediction)
        self.scope_masks = {}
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
        index = PublishedMasks(projection)
        owner._home_tag_index = (key, index)
        return index


def published_masks(c, tx, projection):
    owner = c.tag_governance
    index = published_index(owner, tx, projection)
    revision = c.store.revision(tx)
    with _LOCK:
        saved = getattr(owner, "_home_tag_masks", None)
        if saved and saved[0] is index and saved[1] == revision:
            return index, saved[2]
        visible = index.visible(tx)
        owner._home_tag_masks = (index, revision, visible)
        return index, visible
