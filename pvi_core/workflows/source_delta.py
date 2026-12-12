"""Reuse individual source rows only from a sealed projection and its exact frozen input."""

from bisect import bisect_left

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError


def recipe_digest(frozen):
    return checksum(
        [
            frozen["build_version"],
            frozen["definition"],
            frozen["concepts"],
            [[source[key] for key in ("profile", "model", "vocabulary")] for source in frozen["sources"]],
        ]
    )


def _by_asset(rows):
    return {row["asset_id"]: row for row in rows}


class SourceDelta:
    """Bound the old row cache to one chunk. Both generations are ordered by asset ID."""

    def __init__(self, pub, previous, recipe, dependencies):
        self.pub = pub
        self.previous = previous
        self.recipe = recipe
        self.dependencies = dependencies
        self.loaded = False
        self.sources = {}
        self.last_chunk = None
        self.rows = {}

    def _load(self, tx):
        self.loaded = True
        rows = self.pub.build_records(tx, projection_id=self.previous["projection_id"], state="SUCCEEDED")
        if len(rows) != 1 or rows[0]["checksum"] != self.previous["input_hash"]:
            return
        try:
            old = self.pub.frozen_input(tx, rows[0])
        except (PVIError, OSError):
            # A missing historical input cannot authorize any row-level reuse.
            return
        if recipe_digest(old) != self.recipe:
            return
        self.assets = _by_asset(old["assets"])
        self.corrections = {}
        for event in old["corrections"]:
            self.corrections.setdefault(event["asset_id"], []).append(event)
        self.sources = {
            source["member"]["source_id"]: (_by_asset(source["outputs"]), _by_asset(source["assignments"]))
            for source in old["sources"]
        }

    def matching(self, assets, facts, batches):
        result = {}
        with self.pub.store.read() as tx:
            if not self.loaded:
                self._load(tx)
            if not self.sources:
                return result
            for asset in assets:
                aid = asset["asset_id"]
                if self.assets.get(aid) != asset or self.corrections.get(aid) != facts.get(aid):
                    continue
                for source, _, refs, assignments in batches:
                    sid = source["member"]["source_id"]
                    if sid not in self.sources:
                        continue
                    prior_refs, prior_assignments = self.sources[sid]
                    if prior_refs.get(aid) != refs.get(aid) or prior_assignments.get(aid) != assignments.get(
                        aid
                    ):
                        continue
                    index = bisect_left(self.previous["chunk_ends"], aid)
                    require(index < len(self.previous["chunks"]), "TAG_ARTIFACT_INVALID")
                    cid = self.previous["chunks"][index]
                    if cid != self.last_chunk:
                        self.rows = _by_asset(self.pub.chunk(tx, cid)["rows"])
                        self.last_chunk = cid
                    require(aid in self.rows and sid in self.rows[aid]["sources"], "TAG_ARTIFACT_INVALID")
                    self.dependencies.add(cid)
                    result.setdefault(sid, {})[aid] = self.rows[aid]["sources"][sid]
        return result
