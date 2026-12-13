"""Saved-group discovery. Cache only ranked evidence, never vectors or edits."""

import json
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from threading import Event, Lock
from typing import Literal
from uuid import uuid4

from fastapi import Request
from pydantic import Field
from sqlalchemy import text

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import THRESHOLD, VECTOR_BYTES, _distance, _units, active_pointer
from pvi_core.people.catalog import VISIBLE_FILE_ROWS, edit_face_assignment, save_edit
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.catalog_query import CatalogQuery
from pvi_core.workflows.catalog_query_types import CatalogRule
from services.api.people_newcomers import (
    Assignment,
    Organize,
    membership,
    organize,
    snapshot,
    support_distance,
)

EXACT_LIMIT = 50000
PAIR_LIMIT = 6000000
REFERENCE_LIMIT = 2048
PAGE = 36


class Selection(StrictModel):
    group: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=160)
    faces: list[str] = Field(min_length=1, max_length=10000)
    move_from: str = ""


class Query(StrictModel):
    action: Literal["groups", "references", "search", "page", "preview", "cancel"]
    group: str = ""
    references: list[str] | None = Field(default=None, min_length=1, max_length=REFERENCE_LIMIT)
    other: bool = False
    skipped: bool = False
    wide: bool = False
    rule: CatalogRule | None = None
    token: str = Field(default="", max_length=64)
    offset: int = Field(default=0, ge=0)
    maximum: float = Field(default=THRESHOLD, ge=0, le=1)
    originals: bool = False
    selected: list[str] = Field(default_factory=list, max_length=10000)
    review: Selection | None = None


def stamp(tx, version, candidates):
    pointer = active_pointer(tx)
    watermark = tx.connection.exec_driver_sql("SELECT COALESCE(max(seq),0) FROM people_face_changes").scalar()
    files = []
    if pointer:
        try:
            folder = candidates.root / pointer["generation"]
            for name in sorted(pointer["files"]):
                stat = (folder / name).stat()
                files.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
        except OSError as exc:
            raise PVIError(
                "PEOPLE_INDEX_INVALID", "候选索引文件缺失或不可访问，请维护索引后重新检索。", 409
            ) from exc
    return checksum([version, pointer, watermark, files])


def batches(tx, *, ids=None, assets=None, stop=None):
    """One row per visible observation, even when multiple copies are online."""
    import numpy as np

    conditions = ["length(p.feature)=:size", "a.retired_at IS NULL"]
    args = {"size": VECTOR_BYTES}
    for key, values in (("id", ids), ("asset_id", assets)):
        if values is not None:
            conditions.append(f"p.{key} IN (SELECT value FROM json_each(:{key}))")
            args[key] = json.dumps(list(values))
    sql = f"""SELECT p.id,p.asset_id,p.feature,p.box,a.width,a.height,a.format,
        (SELECT json_group_array(json_array(f.normalized_path,l.display_name,f.size,f.mtime_ns))
         {VISIBLE_FILE_ROWS} AND l.retired_at IS NULL AND f.asset_id=p.asset_id) AS files
        FROM people_faces p JOIN assets a ON a.asset_id=p.asset_id WHERE {" AND ".join(conditions)}"""

    @lru_cache(maxsize=4096)
    def available(files):
        for path, library, size, modified in json.loads(files):
            try:
                info = Path(path).stat()
            except (OSError, ValueError):
                continue
            if (
                S_ISREG(info.st_mode)
                and size in (None, info.st_size)
                and modified in (None, info.st_mtime_ns)
            ):
                return Path(path).name, library
        return None

    rows = tx.connection.execute(text(sql), args)
    for part in rows.partitions(512):
        if stop and stop.is_set():
            raise PVIError("SEARCH_CANCELLED", "已停止检索。", 409)
        good = []
        norms = np.linalg.norm(
            np.frombuffer(b"".join(r.feature for r in part), "<f4").reshape(len(part), -1), axis=1
        )
        for row, valid in zip(part, np.isfinite(norms) & (norms > 0), strict=True):
            if valid:
                file = available(row.files)
                if file:
                    good.append((row, *file))
        if good:
            yield good


def valid_faces(tx, ids):
    return {row.id: row.asset_id for part in batches(tx, ids=ids) for row, _, _ in part}


def targets(tx, state):
    members = membership(state)
    groups = {k: dict(key=k, name=g["name"], size=0, representative=None) for k, g in state["groups"].items()}
    for face in valid_faces(tx, members):
        group = groups[members[face]]
        group["size"] += 1
        group["representative"] = group["representative"] or face
    pending = tx.connection.execute(
        text(f"""SELECT EXISTS(SELECT 1 {VISIBLE_FILE_ROWS}
        AND l.retired_at IS NULL AND NOT EXISTS(SELECT 1 FROM people_scans s WHERE s.asset_id=f.asset_id))""")
    ).scalar()
    return dict(groups=list(groups.values()), threshold=THRESHOLD, unscanned=bool(pending))


def review(tx, body, state, current):
    group = state["groups"].get(body.group)
    require(
        group and valid_faces(tx, group["items"]), "GROUP_CHANGED", "目标组已失效，请重新选择。", status=409
    )
    owners = membership(state)
    available = valid_faces(tx, body.faces)
    invalid, already, conflict = [], [], []
    require(len(set(body.faces)) == len(body.faces), "DUPLICATE_FACES", status=422)
    if body.move_from:
        require(
            len(body.faces) == 1
            and group["name"]
            and sum(g["name"] == group["name"] for g in state["groups"].values()) == 1,
            "GROUP_INVALID",
            "移动前请为目标组设置唯一名称。",
            status=422,
        )
    for face in body.faces:
        if face not in available:
            invalid.append(face)
        elif owners.get(face) == body.group:
            already.append(face)
        elif owners.get(face, "") != body.move_from:
            conflict.append(face)
    return dict(
        changed=body.version != current,
        name=group["name"],
        invalid=invalid,
        already=already,
        conflict=conflict,
        images=len(set(available.values())),
        added=len(body.faces) - len(invalid + already + conflict),
    )


def sample(rows, limit):
    return rows if len(rows) <= limit else [rows[i * len(rows) // limit] for i in range(limit)]


def rank(tx, body, state, candidates, catalog, stop):
    import numpy as np

    group = state["groups"].get(body.group)
    require(group, "GROUP_CHANGED", "请选择有效的人物组。", status=409)
    refs = sorted(valid_faces(tx, group["items"]))
    if body.references:
        require(
            set(body.references) <= set(refs), "MEMBER_CHANGED", "参考人脸已变化，请重新选择。", status=409
        )
        refs = sorted(set(body.references))
    require(refs, "NO_REFERENCE", "没有可用的人脸特征，请检查原图或扫描人脸。", status=409)
    used = sample(refs, REFERENCE_LIMIT)
    reference = sorted((r.id, r.asset_id, r.feature) for part in batches(tx, ids=used) for r, _, _ in part)
    require(len(reference) == len(used), "MEMBER_CHANGED", "参考人脸已失效。", status=409)
    units = _units(np, [r[2] for r in reference])
    selected_assets = None
    rule = body.rule.model_dump(mode="json") if body.rule else None
    empty_filter = False
    if rule:
        # The same catalog rule covers the entire candidate scope. For oversized
        # scopes, apply it again to the complete ANN union before any paging.
        scoped = catalog.execute(tx, rule | {"limit": EXACT_LIMIT + 1}, explanations=False)
        empty_filter = scoped["total_count"] == 0
        if scoped["total_count"] <= EXACT_LIMIT:
            selected_assets = [r["asset_id"] for r in scoped["items"]]
            require(len(selected_assets) == scoped["total_count"], "EXPANSION_SCOPE_INCOMPLETE", status=409)
    scope = "WHERE asset_id IN (SELECT value FROM json_each(:assets))" if selected_assets is not None else ""
    count = tx.connection.execute(
        text(f"SELECT count(*) FROM people_faces {scope}"), {"assets": json.dumps(selected_assets)}
    ).scalar()
    approximate = count > EXACT_LIMIT or count * len(used) > PAIR_LIMIT
    owners, skipped = membership(state), set(state["skipped"])
    hits, capped = None, False
    seeds = []
    if approximate:
        seeds = sample(used, 32 if body.wide else 8)
        hits = {}
        nearest = {}
        for face in seeds:
            require(not stop.is_set(), "SEARCH_CANCELLED", "已停止检索。", status=409)
            result = candidates.search(tx, face, 2048 if body.wide else 512, neighbors_only=True)
            capped |= result["truncated"] or len(result["nearest"]) >= (2048 if body.wide else 512)
            for item in result["nearest"]:
                face_id = item["face_id"]
                hits[face_id] = item["asset_id"]
                nearest[face_id] = min(item["distance"], nearest.get(face_id, 1.0))
        if hits and rule and selected_assets is None:
            rule["filters"]["gallery_assets"] = list(set(hits.values()))
            filtered = catalog.execute(tx, rule | {"limit": len(hits) or 1}, explanations=False)
            selected_assets = [row["asset_id"] for row in filtered["items"]]
        if selected_assets is not None:
            allowed = set(selected_assets)
            hits = {k: v for k, v in hits.items() if v in allowed}
        hits = [
            k
            for k in hits
            if owners.get(k) != body.group
            and (body.other or k not in owners)
            and (body.skipped or k not in skipped)
        ]
        limit = min(EXACT_LIMIT, PAIR_LIMIT // len(used))
        if len(hits) > limit:
            capped = True
            hits = sorted(hits, key=lambda face: (nearest[face], face))[:limit]
    ranked = []
    for part in batches(tx, ids=hits, assets=selected_assets, stop=stop):
        pool = [
            (r, name, lib)
            for r, name, lib in part
            if owners.get(r.id) != body.group
            and (body.other or r.id not in owners)
            and (body.skipped or r.id not in skipped)
        ]
        if not pool:
            continue
        scores = _distance(np, _units(np, [r.feature for r, _, _ in pool]), units)
        orders = np.argsort(scores, axis=1, kind="stable")
        for (row, name, library), distances, order in zip(pool, scores, orders, strict=True):
            seen = {row.asset_id}
            evidence = []
            for i in order:
                face, asset, _ = reference[i]
                if asset not in seen:
                    seen.add(asset)
                    evidence.append(dict(face=face, asset=asset, distance=float(distances[i])))
                    if len(evidence) == 3:
                        break
            if evidence:
                owner = owners.get(row.id)
                score = support_distance(evidence)
                ranked.append(
                    dict(
                        face=row.id,
                        asset=row.asset_id,
                        score=score,
                        evidence=evidence,
                        owner=owner,
                        name=state["groups"][owner]["name"] if owner else "",
                        skipped=row.id in skipped,
                        file=name,
                        library=library,
                        format=row.format,
                        box=json.loads(row.box),
                        width=row.width,
                        height=row.height,
                    )
                )
    ranked.sort(key=lambda r: (r["score"], r["face"]))
    return dict(
        ranked=ranked,
        complete=not approximate and len(used) == len(refs),
        capped=capped,
        seeds=len(seeds),
        recall_limit=(2048 if body.wide else 512) if seeds else None,
        used=len(used),
        references=len(refs),
        empty_filter=empty_filter,
    )


def page(result, body):
    rows = [row for row in result["ranked"] if row["score"] <= body.maximum]
    hidden = set(body.selected).difference(row["face"] for row in rows)
    if body.originals:
        images = {}
        for row in rows:
            images.setdefault(row["asset"], []).append(row)
        # Keep all instances adjacent, even if a crowded image spans pages.
        rows = [row for items in images.values() for row in items]
    return {k: v for k, v in result.items() if k != "ranked"} | dict(
        items=rows[body.offset : body.offset + PAGE],
        count=len(rows),
        total_known=result["complete"],
        hidden=sorted(hidden),
        page_size=PAGE,
        strict=not rows and bool(result["ranked"]),
    )


def register_expansion(app, c, mutate, candidates, context):
    catalog = CatalogQuery(c.store, c.assets, c.tag_projection)
    cache, running, lock = OrderedDict(), {}, Lock()

    @app.post("/api/people/expand")
    def read(body: Query):
        token = body.token
        if body.action == "cancel":
            with lock:
                if token in running:
                    running[token].set()
                cache.pop(token, None)
            return {}
        with c.store.read() as tx:
            _, state, version, _ = snapshot(tx, context)
            if body.action == "groups":
                return targets(tx, state)
            if body.action == "preview":
                require(body.review, "SELECTION_EMPTY", status=422)
                return review(tx, body.review, state, stamp(tx, version, candidates))
            if body.action == "references":
                ids = state["groups"].get(body.group, {}).get("items", [])
                faces = sorted(valid_faces(tx, ids))
                return dict(items=faces[body.offset : body.offset + PAGE], count=len(faces))
            current = stamp(tx, version, candidates)
            revisions = tx.connection.execute(text("SELECT name,value FROM revisions ORDER BY name")).all()
            scope = checksum([current, [tuple(row) for row in revisions]])
            if body.action == "page":
                with lock:
                    result = cache.get(token)
                require(
                    result and result["scope"] == scope and result["group"] == body.group,
                    "SEARCH_CHANGED",
                    "结果已过期，请重新检索并复核选择。",
                    status=409,
                )
                return page(result, body)
            token = token or uuid4().hex
            with lock:
                require(
                    token not in running and token not in cache and len(running) < 3,
                    "SEARCH_BUSY",
                    "检索中，请稍后重试。",
                    status=409,
                )
                running[token] = stop = Event()
            try:
                result = rank(tx, body, state, candidates, catalog, stop)
                result.update(version=current, scope=scope, group=body.group, token=token)
                with lock:
                    if not stop.is_set():
                        cache[token] = result
                        while len(cache) > 3:
                            cache.popitem(last=False)
                return page(result, body)
            finally:
                with lock:
                    running.pop(token, None)

    @app.post("/api/people/expand/confirm")
    def confirm(body: Selection, request: Request):
        def write(tx):
            revision, state, version, _ = snapshot(tx, context)
            check = review(tx, body, state, stamp(tx, version, candidates))
            changed = check["invalid"] + check["already"] + check["conflict"]
            if changed or check["changed"]:
                raise PVIError(
                    "EXPANSION_CHANGED",
                    "人物或索引已变化，请重新检索并复核。",
                    409,
                    affected_faces=changed or body.faces,
                )
            if body.move_from:
                from services.api.people import Edit

                request_edit = Edit(version=version, action="assign", face=body.faces[0], name=check["name"])
                key, _ = edit_face_assignment(state, request_edit)
                require(key == body.group, "GROUP_CHANGED", status=409)
                result = save_edit(tx, revision + 1, state, revision, key)
            else:
                batch = Organize(
                    version=version,
                    assignments=[Assignment(face=face, target_group=body.group) for face in body.faces],
                )
                result = organize(tx, batch, context)
            return 200, result | {"undo_version": snapshot(tx, context)[2]}

        return mutate(request, write)
