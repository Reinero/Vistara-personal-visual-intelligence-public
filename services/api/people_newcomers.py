"""Read-only newcomer recommendations and explicit, reversible per-face assignment."""

import json
from collections import defaultdict
from functools import lru_cache
from typing import Literal
from uuid import uuid4

from fastapi import Query, Request
from pydantic import Field, model_validator
from sqlalchemy import text

from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import ELIGIBLE, THRESHOLD, _distance, _units
from pvi_core.people.catalog import Catalog, face_state, save_edit
from pvi_core.platform.config import StrictModel

# Use exact comparison against saved exemplars within a fixed memory/work budget.
EXACT_REFERENCE_LIMIT = 6000
NEAR_LIMIT = THRESHOLD
CONFIDENT_SCORE = 0.048
MIN_MARGIN = 0.013
SINGLE_SCORE = 0.018
SINGLE_MARGIN = 0.024

SAVED = """saved AS MATERIALIZED (
    SELECT json_each.key AS id, value AS group_id FROM json_each(:members)
)"""
VISIBLE_SAVED = f"""
    WITH {SAVED}
    SELECT s.group_id,p.id,p.asset_id,p.position
    FROM saved s JOIN people_faces p ON p.id=s.id WHERE {ELIGIBLE}
"""


class Assignment(StrictModel):
    face: str = Field(min_length=1, max_length=256)
    target_group: str = Field(default="", max_length=128)
    name: str = Field(default="", max_length=120)

    @model_validator(mode="after")
    def target(self):
        self.name = self.name.strip()
        if bool(self.target_group) == bool(self.name):
            raise ValueError("choose an existing group or name a new group")
        return self


class Organize(StrictModel):
    version: str = Field(min_length=1, max_length=160)
    assignments: list[Assignment] = Field(min_length=1, max_length=10000)


def membership(state):
    return {ident: key for key, group in state["groups"].items() for ident in group["items"]}


def snapshot(tx, indexed_context):
    indexed = indexed_context(tx)[1]
    revision, state, _, version = face_state(tx)
    return revision, state, indexed or version, bool(indexed)


def active_groups(tx, state, members):
    rows = tx.connection.execute(text(f"""
        SELECT group_id,count(*) AS size,min(position) AS first
        FROM ({VISIBLE_SAVED}) GROUP BY group_id
    """), {"members": json.dumps(members)}).all()
    positions = [row.first for row in rows]
    reps = dict(tx.connection.execute(text("""
        SELECT position,id FROM people_faces WHERE position IN (SELECT value FROM json_each(:positions))
    """), {"positions": json.dumps(positions)}).all())
    return {row.group_id: {"key": row.group_id, "name": state["groups"][row.group_id]["name"],
                          "size": row.size, "representative": reps[row.first]} for row in rows}


def latest_batch(tx):
    return tx.connection.execute(text("""
        SELECT job_id FROM jobs WHERE kind='people.scan' AND state NOT IN ('QUEUED','RUNNING')
        ORDER BY created_at DESC,rowid DESC LIMIT 1
    """)).scalar()


def newcomer_rows(tx, members, scope, batch, after, limit):
    condition = "AND ps.job_id=:batch" if scope == "batch" else ""
    return tx.connection.execute(text(f"""
        WITH {SAVED}
        SELECT p.id,p.position,p.asset_id,p.feature,
               (SELECT min(f.normalized_path) FROM asset_files f JOIN libraries l USING(library_id)
                WHERE f.asset_id=p.asset_id AND f.status='AVAILABLE' AND l.enabled=1) AS path
        FROM people_faces p JOIN people_scans ps USING(asset_id)
        LEFT JOIN saved s ON p.id=s.id
        WHERE p.position>:after AND s.id IS NULL AND {ELIGIBLE} {condition}
        ORDER BY p.position LIMIT :limit
    """), {"members": json.dumps(members), "batch": batch, "after": after, "limit": limit}).all()


def support_distance(nearest):
    """Mean of the closest two distinct source images, or the only real sample."""
    top = nearest[:2]
    return sum(item["distance"] for item in top) / len(top)


def classify(row, evidence, groups, complete, representative):
    by_group = defaultdict(list)
    for key, face, asset, distance in sorted(evidence, key=lambda item: (item[3], item[1])):
        if key not in groups or asset == row.asset_id or any(item["asset"] == asset for item in by_group[key]):
            continue
        if len(by_group[key]) < 3:
            by_group[key].append({"face": face, "asset": asset, "distance": distance})
    candidates = []
    for key, nearest in by_group.items():
        score = support_distance(nearest)
        candidates.append(groups[key] | {"score": score, "evidence": nearest})
    candidates.sort(key=lambda choice: (choice["score"], choice["key"]))
    close = [choice for choice in candidates if choice["evidence"][0]["distance"] <= NEAR_LIMIT]
    # Margin is measured against the actual runner-up even when it just misses the display radius.
    winner = candidates[0] if candidates else None
    margin = candidates[1]["score"] - winner["score"] if len(candidates) > 1 else None
    category, target = ("none" if complete else "compare"), None
    if close:
        category = "compare"
        if complete and winner in close:
            if winner["size"] == 1:
                decisive = winner["score"] <= SINGLE_SCORE and (margin is None or margin >= SINGLE_MARGIN)
            else:
                decisive = (len(winner["evidence"]) >= 2 and winner["score"] <= CONFIDENT_SCORE
                            and winner["evidence"][1]["distance"] <= NEAR_LIMIT
                            and (margin is None or margin >= MIN_MARGIN))
            if decisive:
                category, target = "recommended", winner["key"]
    shown = candidates[:2] if category == "compare" and close else close[:2]
    for choice in shown:
        choice["representative"] = representative(choice["key"])
    return {"face": row.id, "asset": row.asset_id, "name": (row.path or "").replace(chr(92), "/").rsplit("/", 1)[-1],
            "status": category, "target": target, "candidates": shown, "margin": margin}


def cluster_unmatched(rows, results, distance):
    clusters = []
    for row, result in zip(rows, results, strict=True):
        if result["status"] != "none":
            continue
        group = next((group for group in clusters if all(
            row.asset_id != member.asset_id and distance(row, member) <= NEAR_LIMIT for member, _ in group
        )), None)
        if group is None:
            clusters.append([(row, result)])
        else:
            group.append((row, result))
    for group in clusters:
        if len(group) > 1:
            for _, result in group:
                result["similar_group"] = group[0][0].id
    return results


def recommend(tx, rows, groups, members, indexed, candidates):
    saved = tx.connection.execute(text(f"""
        WITH {SAVED}
        SELECT s.group_id,p.id,p.asset_id,{"p.feature" if indexed else "NULL"} AS feature
        FROM saved s JOIN people_faces p ON p.id=s.id
        WHERE {ELIGIBLE} LIMIT :limit
    """),
        {"members": json.dumps(members), "limit": EXACT_REFERENCE_LIMIT + 1 if indexed else 2**31 - 1}).all()
    def representative(key):
        return groups[key]["representative"]

    if not indexed:
        catalog = Catalog(tx)
        refs = defaultdict(list)
        for row in saved:
            refs[row.group_id].append(row.id)

        @lru_cache(maxsize=None)
        def medoid(key):
            return catalog.rep(refs[key])

        results = [classify(row, [(ref.group_id, ref.id, ref.asset_id, catalog.distance(row.id, ref.id))
                                  for ref in saved], groups, True, medoid) for row in rows]
        return cluster_unmatched(rows, results, lambda a, b: catalog.distance(a.id, b.id))

    if len(saved) <= EXACT_REFERENCE_LIMIT:
        import numpy as np

        query = _units(np, [row.feature for row in rows])
        if saved:
            reference = _units(np, [item.feature for item in saved])
            distances = _distance(np, query, reference)
        else:
            distances = [[] for _ in rows]
        results = [classify(row, [(ref.group_id, ref.id, ref.asset_id, float(distance))
                                  for ref, distance in zip(saved, scores, strict=True)],
                            groups, True, representative)
                   for row, scores in zip(rows, distances, strict=True)]
        if sum(result["status"] == "none" for result in results) > 1:
            positions = {row.id: i for i, row in enumerate(rows)}
            pairwise = _distance(np, query, query)
            return cluster_unmatched(rows, results, lambda a, b: pairwise[positions[a.id], positions[b.id]])
        return results

    results = []
    for row in rows:
        near = candidates.search(tx, row.id, 64)
        evidence = [(members.get(item["face_id"]), item["face_id"], item["asset_id"], item["distance"])
                    for item in near["nearest"]]
        results.append(classify(row, evidence, groups, near["radius_complete"], representative))
    return results


def organize(tx, body, indexed_context):
    revision, state, version, _ = snapshot(tx, indexed_context)
    assignments = {row.face: row for row in body.assignments}
    if len(assignments) != len(body.assignments):
        raise PVIError("DUPLICATE_FACES", "同一张人脸只能提交一个目标。", 422)
    members = membership(state)
    eligible = set(tx.connection.execute(text(f"""
        SELECT p.id FROM people_faces p WHERE p.id IN (SELECT value FROM json_each(:faces)) AND {ELIGIBLE}
    """), {"faces": json.dumps(list(assignments))}).scalars())
    targets = {row.target_group for row in assignments.values() if row.target_group}
    valid_targets = set(tx.connection.execute(text(f"""
        SELECT DISTINCT group_id FROM ({VISIBLE_SAVED})
    """), {"members": json.dumps({face: key for face, key in members.items() if key in targets})}).scalars())
    names = {group["name"] for group in state["groups"].values()}
    changed = [face for face, row in assignments.items() if
               face in members or face not in eligible or
               (row.target_group and row.target_group not in valid_targets) or
               (row.name and row.name in names)]
    if body.version != version or changed:
        raise PVIError("NEWCOMERS_CHANGED", "人物或目标组已变化，请保留选择并复核后重新确认。", 409,
                       affected_faces=changed)

    created = {}
    counts = defaultdict(int)
    for face, row in assignments.items():
        key = row.target_group
        if not key:
            if row.name not in created:
                created[row.name] = uuid4().hex
                state["groups"][created[row.name]] = {"name": row.name, "items": []}
            key = created[row.name]
        state["groups"][key]["items"].append(face)
        counts[key] += 1
    state["skipped"] = [face for face in state["skipped"] if face not in assignments]
    result = save_edit(tx, revision + 1, state, revision, None)
    return result | {"assigned": len(assignments),
                     "groups": [{"key": key, "name": state["groups"][key]["name"], "count": count}
                                for key, count in counts.items()]}


def register_newcomers(app, c, mutate, candidates, indexed_context):
    @app.get("/api/people/newcomers")
    def read(scope: Literal["batch", "all"] = "batch", after: int = Query(-1, ge=-1),
             version: str = Query("", max_length=160), batch: str = Query("", max_length=128),
             limit: int = Query(36, ge=1, le=48)):
        with c.store.read() as tx:
            _, state, current_version, indexed = snapshot(tx, indexed_context)
            current_batch = latest_batch(tx) if scope == "batch" else None
            if ((version and version != current_version) or
                    (batch and batch != current_batch)):
                raise PVIError("NEWCOMERS_CHANGED", "待整理内容已变化，请刷新后复核。", 409)
            members = membership(state)
            rows = newcomer_rows(tx, members, scope, current_batch, after, limit + 1)
            page = rows[:limit]
            groups = active_groups(tx, state, members)
            items = recommend(tx, page, groups, members, indexed, candidates) if page else []
        return {"version": current_version, "batch": current_batch, "groups": list(groups.values()), "items": items,
                "next_after": page[-1].position if len(rows) > limit else None}

    @app.post("/api/people/newcomers/organize")
    def write(body: Organize, request: Request):
        return mutate(request, lambda tx: (200, organize(tx, body, indexed_context)))
