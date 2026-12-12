"""Appearance groups in the current PVI database; membership is always per observation."""

import json
from bisect import bisect_right
from collections import defaultdict
from uuid import uuid4

from sqlalchemy import text

from pvi_core.kernel.navigation import film_neighbors, film_window
from pvi_core.kernel.types import PVIError
from pvi_core.people.distances import graph_metadata, load_square

VISIBLE_FILE_ROWS = """FROM asset_files f JOIN libraries l USING(library_id)
 LEFT JOIN asset_visibility v ON v.asset_id=f.asset_id
 WHERE l.enabled=1 AND f.status='AVAILABLE' AND COALESCE(v.hidden,0)=0"""
VISIBLE = f"SELECT DISTINCT f.asset_id {VISIBLE_FILE_ROWS}"


def original_face_source(tx, mode, group):
    """Return a bound SQL source for original-image face counts and natural order."""
    if not group:
        return "SELECT asset_id,position AS ordinal FROM people_faces", {}
    saved = """FROM json_each((
        SELECT state FROM people_edits ORDER BY rev DESC LIMIT 1
    ), '$.groups') AS saved WHERE saved.key=:original_group"""
    args = {"original_group": group}
    if tx.connection.execute(text("SELECT 1 " + saved), args).scalar():
        return ("""
            SELECT f.asset_id, faces.key AS ordinal
            FROM people_faces f JOIN json_each((
                SELECT saved.value """ + saved + """
            ), '$.items') faces ON f.id=faces.value
        """), args

    return candidate_face_source(tx, mode, group)


def clustering_step(heights, mode):
    threshold = 0.06254200637340546
    if mode.startswith("step-"):
        try:
            step = int(mode[5:])
        except ValueError:
            step = -1
        if not 0 <= step <= len(heights):
            raise PVIError("INVALID_STEP", "粒度已变化，请刷新", 409)
        return step
    if mode == "hdb":
        return bisect_right(heights, threshold)
    if mode not in {"fine", "standard", "coarse"}:
        raise PVIError("INVALID_MODE", "未知算法或粒度", 422)
    return bisect_right(heights, threshold * {"fine": 0.85, "standard": 1, "coarse": 1.15}[mode])


def candidate_face_source(tx, mode, group):
    # Cluster ordinals index the ordered observations, including hidden ones.
    # Membership and exclusion of saved faces are resolved before aggregating assets.
    if mode == "hdb":
        source = """SELECT f.asset_id, f.ordinal, f.id FROM indexed_faces f
            JOIN json_each((SELECT density FROM people_index)) d ON d.key=f.ordinal
            WHERE (CASE WHEN d.value >= 0 THEN 'h' || d.value ELSE 'single-' || f.id END)=:candidate_group"""
        args = {"candidate_group": group}
    else:
        tree = json.loads(tx.connection.execute(text("SELECT tree FROM people_index")).scalar_one())
        heights = sorted({row[2] for row in tree})
        step = clustering_step(heights, mode)
        count = tx.connection.execute(text("SELECT count(*) FROM people_faces")).scalar_one()
        positions = tree_group_positions(tree, heights[step - 1] if step else None, count, group)
        source = """SELECT f.asset_id, leaf.key AS ordinal, f.id FROM json_each(:candidate_positions) leaf
            JOIN indexed_faces f ON f.ordinal=leaf.value"""
        args = {"candidate_positions": json.dumps(positions)}
    return ("""
        WITH indexed_faces AS (
            SELECT id,asset_id,row_number() OVER (ORDER BY position)-1 AS ordinal FROM people_faces
        ), matching_faces AS (""" + source + """)
        SELECT asset_id,ordinal FROM matching_faces
        WHERE id NOT IN (
            SELECT member.value FROM json_each((
                SELECT state FROM people_edits ORDER BY rev DESC LIMIT 1
            ), '$.groups') g JOIN json_each(g.value, '$.items') member
            WHERE member.type='text'
        )
    """), args


def tree_group_positions(tree, cut, count, group):
    try:
        node = int(group[1:])
    except ValueError:
        return []
    if node < 0 or group != f"t{node}":
        return []
    children, joined = {}, set()
    if cut is not None:
        for index, (left, right, height, _) in enumerate(tree):
            if height > cut:
                break
            leaves = int(left), int(right)
            children[count + index] = leaves
            joined.update(leaves)
    if node in joined or (node >= count and node not in children):
        return []

    positions, pending = [], [node]
    while pending:
        current = pending.pop()
        if current < count:
            positions.append(current)
        else:
            pending.extend(reversed(children[current]))
    return positions


def current(tx):
    row = tx.connection.execute(
        text("SELECT rev,state,previous FROM people_edits ORDER BY rev DESC LIMIT 1")
    ).first()
    return (row.rev, json.loads(row.state), row.previous) if row else (0, {"groups": {}, "skipped": []}, -1)


def gallery_revision(tx):
    index = tx.connection.execute(text("SELECT revision FROM people_index")).scalar_one()
    edits = tx.connection.execute(text("SELECT COALESCE(MAX(rev),0) FROM people_edits")).scalar_one()
    return [index, edits]


def restrict_state(state, existing):
    groups = {}
    for key, group in state["groups"].items():
        members = [i for i in group["items"] if i in existing]
        if members:
            groups[key] = dict(group, items=members)
    return {"groups": groups, "skipped": [i for i in state["skipped"] if i in existing]}


def edit_face_assignment(state, req):
    """Apply a visible face's manual assignment, returning (group, changed)."""
    groups = state["groups"]
    face = req.face
    group = None
    if req.action == "assign":
        name = req.name.strip()
        if not name:
            raise PVIError("GROUP_INVALID", "请填写人物名称", 422)
        group = next((key for key, item in groups.items() if item["name"] == name), None)
        if group and face in groups[group]["items"] and face not in state["skipped"]:
            return group, False
    for key, item in list(groups.items()):
        if face in item["items"]:
            item["items"] = [member for member in item["items"] if member != face]
            if not item["items"]:
                del groups[key]
    state["skipped"] = [member for member in state["skipped"] if member != face]
    if req.action == "skip":
        state["skipped"].append(face)
    elif req.action == "assign":
        if group and group in groups:
            groups[group]["items"].append(face)
        else:
            group = uuid4().hex
            groups[group] = {"name": name, "items": [face]}
    return group, True


def version_stamp(tx, index_rev, edit_rev):
    catalog_rev = tx.connection.execute(text("SELECT value FROM revisions WHERE name='catalog'")).scalar_one()
    return f"{index_rev}:{edit_rev}:{catalog_rev}"


def face_state(tx):
    rev, state, previous = current(tx)
    index_rev = tx.connection.execute(text("SELECT revision FROM people_index")).scalar_one()
    return rev, state, previous, version_stamp(tx, index_rev, rev)


def save_edit(tx, revision, state, previous, group):
    tx.connection.execute(
        text("INSERT INTO people_edits VALUES(:rev,:state,:previous)"),
        dict(rev=revision, state=json.dumps(state, ensure_ascii=False), previous=previous),
    )
    return {"revision": revision, "group": group}


def asset_faces(tx, asset_id, version=None):
    if not tx.connection.execute(text(f"SELECT 1 WHERE :id IN ({VISIBLE})"), {"id": asset_id}).scalar():
        raise PVIError("NOT_FOUND", "图片不可用", 404)
    if version is None:
        _, state, _, version = face_state(tx)
    else:
        _, state, _ = current(tx)
    rows = tx.connection.execute(text(
        "SELECT id FROM people_faces WHERE asset_id=:id ORDER BY position"
    ), {"id": asset_id}).scalars()
    memberships = {face: (key, group["name"]) for key, group in state["groups"].items()
                   for face in group["items"] if group["name"]}
    faces = []
    for face in rows:
        key, name = memberships.get(face, (None, None))
        faces.append({"id": face, "group": key, "name": name})
    scanned = tx.connection.execute(text(
        "SELECT 1 FROM people_scans WHERE asset_id=:id"
    ), {"id": asset_id}).scalar()
    return {"faces": faces, "version": version, "scanned": bool(scanned)}


def visible_face_edit(tx, req):
    rev, state, _, version = face_state(tx)
    if req.version != version:
        raise PVIError("REVISION_CONFLICT", "图库或整理组已变化，请刷新重试", 409)
    if not tx.connection.execute(text(
        f"SELECT 1 FROM people_faces WHERE id=:id AND asset_id IN ({VISIBLE})"
    ), {"id": req.face}).scalar():
        raise PVIError("MEMBER_CHANGED", "此人物已不可用", 409)
    group, changed = edit_face_assignment(state, req)
    return save_edit(tx, rev + 1, state, rev, group) if changed else {"revision": rev, "group": group}


def people_filmstrip(assets, anchor):
    ids = list(dict.fromkeys(assets))
    if anchor not in ids:
        return film_neighbors([anchor], 0, 1, 0)
    position = ids.index(anchor)
    first, count = film_window(len(ids), position)
    return film_neighbors(ids[first:first + count], position, len(ids), first)


class Catalog:
    def __init__(self, tx, *, membership_only=False):
        row = tx.connection.execute(text("SELECT revision,tree,density FROM people_index")).mappings().one()
        self.index_rev = row["revision"]
        self.tree = json.loads(row["tree"])
        self.heights = sorted({r[2] for r in self.tree})
        self.density = json.loads(row["density"])
        records = tx.connection.execute(
            text(f"SELECT p.id,p.asset_id,p.position,a.format,"
                 f"EXISTS(SELECT 1 {VISIBLE_FILE_ROWS} AND f.asset_id=p.asset_id) AS eligible "
                 "FROM people_faces p JOIN assets a ON a.asset_id=p.asset_id ORDER BY p.position")
        ).all()
        self.ids = [r.id for r in records]
        self.graph = graph_metadata(tx)
        self.features = None
        if self.graph:
            if self.graph["count"] != len(records) or len(self.density) != len(records):
                raise PVIError("PEOPLE_INDEX_INVALID", "人物分组与观测数不一致", 409)
            self.tx = tx
        elif not membership_only:
            self.dist = load_square(tx, len(self.ids))
        self.pos = {r.id: i for i, r in enumerate(records)}
        self.assets = {r.id: r.asset_id for r in records if r.eligible}
        self.formats = {r.id: r.format for r in records if r.eligible}
        self.rev, self.state, self.previous = current(tx)
        self.version = version_stamp(tx, self.index_rev, self.rev)

    def distance(self, a, b):
        if self.graph:
            if a == b:
                return 0.0
            vectors = self.units()
            similarity = float(vectors[self.pos[a]] @ vectors[self.pos[b]])
            return max(0., min(1., (29.18642234802246 - 29.186418533325195 * similarity) / 58.37284469604492))
        return self.dist[self.pos[a] * len(self.ids) + self.pos[b]]

    def units(self):
        if self.features is None:
            import numpy as np

            from pvi_core.people.ann import _units

            rows = self.tx.connection.exec_driver_sql("SELECT feature FROM people_faces ORDER BY position")
            self.features = _units(np, (row[0] for row in rows))
        return self.features

    def rep(self, items):
        if self.graph and len(items) > 1:
            vectors = self.units()[[self.pos[item] for item in items]]
            scores = vectors @ vectors.sum(axis=0)
            return min(zip(-scores, items))[1]
        return min(items, key=lambda a: (sum(self.distance(a, b) for b in items), a))

    def groups(self, mode, *, portraits=True):
        step = clustering_step(self.heights, mode)
        taken = set()
        rows = []

        def add(key, name, items, saved):
            visible = [i for i in items if i in self.assets and i not in taken]
            if visible:
                group = dict(key=key, name=name, items=visible, saved=saved)
                if portraits:
                    representative = self.rep(visible)
                    group.update(rep=representative, distances=[self.distance(representative, i) for i in visible])
                rows.append(group)
                taken.update(visible)

        for key, g in self.state["groups"].items():
            add(key, g["name"], g["items"], True)
        n = len(self.ids)
        if mode == "hdb":
            buckets = defaultdict(list)
            for i, label in zip(self.ids, self.density, strict=True):
                buckets[f"h{label}" if label >= 0 else "single-" + i].append(i)
            for key, items in buckets.items():
                add(key, "", items, False)
        else:
            nodes = {i: [k] for i, k in enumerate(self.ids)}
            for idx, (a, b, height, _) in enumerate(self.tree):
                if not step or height > self.heights[step - 1]:
                    break
                nodes[n + idx] = nodes.pop(int(a)) + nodes.pop(int(b))
            for key, items in nodes.items():
                add("t" + str(key), "", items, False)
        rows.sort(key=lambda g: (not g["saved"], -len(g["items"]), g["key"]))
        return rows, step

    def gallery_groups(self):
        # Keep every original in one section. Prefer named groups, then saved
        # anonymous groups, then the default clustering's largest candidate.
        groups, _ = self.groups("standard", portraits=False)
        groups.sort(key=lambda group: (not bool(group["name"]), not group["saved"]))
        assigned = {}
        for group in groups:
            key = group["key"]
            label = group["name"] or ("匿名组 " if group["saved"] else "候选组 ") + key[:8]
            priority = 0 if group["name"] else 1 if group["saved"] else 2
            for face in group["items"]:
                assigned.setdefault(self.assets[face], (key, label, priority))
        return json.dumps(assigned, ensure_ascii=False)

    def around(self, mode, group, anchor):
        if group:
            selected = next((item for item in self.groups(mode, portraits=False)[0] if item["key"] == group), None)
            if selected is None:
                return film_neighbors([anchor], 0, 1, 0)
            return people_filmstrip((self.assets[face] for face in selected["items"]), anchor)
        return people_filmstrip(self.assets.values(), anchor)

    def recommendations(self, ident):
        if ident not in self.assets:
            raise PVIError("NOT_FOUND", "人物已不可用", 404)
        result = []
        for key, g in self.state["groups"].items():
            items = [k for k in g["items"] if k in self.assets]
            if not items or ident in items:
                continue
            value, closest = min((self.distance(ident, i), i) for i in items)
            result.append(
                dict(
                    key=key,
                    name=g["name"],
                    distance=value,
                    closest=closest,
                    rep=self.rep(items),
                    size=len(items),
                )
            )
        return sorted(result, key=lambda r: (r["distance"], r["key"]))[:3]

    def view(self, mode, *, portraits=None):
        groups, step = self.groups(mode, portraits=portraits is None)
        if portraits is not None:
            portraits(groups)
        assigned = {i for g in groups if g["saved"] for i in g["items"]}
        return dict(
            version=self.version,
            **({"max_complete_distance": 0.06254200637340546 * 1.15} if self.graph else {}),
            faces=[dict(id=i, asset=a, format=self.formats.get(i, "")) for i, a in self.assets.items()],
            groups=groups,
            step=step,
            steps=len(self.heights),
            canUndo=self.previous >= 0,
            pending=[i for i in self.assets if i not in assigned],
            skipped=[i for i in self.state["skipped"] if i in self.assets],
        )

    def edit(self, tx, req):
        if req.version != self.version:
            raise PVIError("REVISION_CONFLICT", "图库或整理组已变化，请刷新重试", 409)
        previous = self.rev
        selected_group = None
        state = self.state
        groups = state["groups"]
        if req.action == "undo":
            if self.previous < 0:
                raise PVIError("NO_UNDO", "没有可撤销的整理", 409)
            previous = -1
            state = {"groups": {}, "skipped": []}
            if self.previous:
                row = tx.connection.execute(
                    text("SELECT state,previous FROM people_edits WHERE rev=:r"), {"r": self.previous}
                ).one()
                state, previous = restrict_state(json.loads(row.state), self.pos), row.previous
        elif req.action == "save-group":
            group = next((g for g in self.groups(req.mode)[0] if g["key"] == req.group), None)
            if not group or not req.name.strip():
                raise PVIError("GROUP_INVALID", "请选择有效组并填写组名", 422)
            name = req.name.strip()
            if group["saved"]:
                selected_group = group["key"]
                groups[selected_group]["name"] = name
            else:
                selected_group = next((key for key, item in groups.items() if item["name"] == name), None)
                if selected_group:
                    groups[selected_group]["items"].extend(group["items"])
                else:
                    selected_group = uuid4().hex
                    groups[selected_group] = dict(name=name, items=group["items"])
            marked = set(group["items"])
            state["skipped"] = [face for face in state["skipped"] if face not in marked]
        elif req.action == "merge-group":
            candidate = next((g for g in self.groups(req.mode, portraits=False)[0]
                              if g["key"] == req.group and not g["saved"]), None)
            target = groups.get(req.target_group)
            if not candidate or not target or not any(face in self.assets for face in target["items"]):
                raise PVIError("GROUP_CHANGED", "候选组或目标人物组已变化，请刷新后重试。", 409)
            marked = set(candidate["items"])
            target["items"].extend(candidate["items"])
            state["skipped"] = [face for face in state["skipped"] if face not in marked]
            selected_group = req.target_group
        elif req.action in {"assign", "unassign", "skip"}:
            if req.face not in self.assets:
                raise PVIError("MEMBER_CHANGED", "此人物已不可用", 409)
            selected_group, changed = edit_face_assignment(state, req)
            if not changed:
                return {"revision": self.rev, "group": selected_group}
        else:
            i = req.face
            if i not in self.assets or any(i in g["items"] for g in groups.values()):
                raise PVIError("MEMBER_CHANGED", "此人物已整理或不可用", 409)
            state["skipped"] = [k for k in state["skipped"] if k != i]
            if req.action == "stash":
                groups[uuid4().hex] = dict(name="", items=[i])
            elif req.action == "merge":
                if req.group not in {r["key"] for r in self.recommendations(i)}:
                    raise PVIError("GROUP_CHANGED", "请重新查看推荐", 409)
                groups[req.group]["items"].append(i)
        tx.connection.execute(
            text("INSERT INTO people_edits VALUES(:rev,:state,:previous)"),
            dict(rev=self.rev + 1, state=json.dumps(state, ensure_ascii=False), previous=previous),
        )
        return {"revision": self.rev + 1, "group": selected_group}
