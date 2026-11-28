"""Appearance groups in the current PVI database; membership is always per observation."""

import json
from array import array
from bisect import bisect_right
from collections import defaultdict
from uuid import uuid4

from sqlalchemy import text

from pvi_core.kernel.types import PVIError

VISIBLE_FILE_ROWS = """FROM asset_files f JOIN libraries l USING(library_id)
 LEFT JOIN asset_visibility v ON v.asset_id=f.asset_id
 WHERE l.enabled=1 AND f.status='AVAILABLE' AND COALESCE(v.hidden,0)=0"""
VISIBLE = f"SELECT DISTINCT f.asset_id {VISIBLE_FILE_ROWS}"


def current(tx):
    row = tx.connection.execute(
        text("SELECT rev,state,previous FROM people_edits ORDER BY rev DESC LIMIT 1")
    ).first()
    return (row.rev, json.loads(row.state), row.previous) if row else (0, {"groups": {}, "skipped": []}, -1)


def restrict_state(state, existing):
    groups = {}
    for key, group in state["groups"].items():
        members = [i for i in group["items"] if i in existing]
        if members:
            groups[key] = dict(group, items=members)
    return {"groups": groups, "skipped": [i for i in state["skipped"] if i in existing]}


class Catalog:
    def __init__(self, tx):
        row = tx.connection.execute(text("SELECT * FROM people_index")).mappings().one()
        self.index_rev = row["revision"]
        self.tree = json.loads(row["tree"])
        self.heights = sorted({r[2] for r in self.tree})
        self.density = json.loads(row["density"])
        self.dist = array("f")
        self.dist.frombytes(row["distances"])
        records = tx.connection.execute(
            text(f"SELECT p.id,p.asset_id,p.position,"
                 f"EXISTS(SELECT 1 {VISIBLE_FILE_ROWS} AND f.asset_id=p.asset_id) AS eligible "
                 "FROM people_faces p ORDER BY p.position")
        ).all()
        self.ids = [r.id for r in records]
        self.pos = {r.id: r.position for r in records}
        self.assets = {r.id: r.asset_id for r in records if r.eligible}
        self.rev, self.state, self.previous = current(tx)
        catalog_rev = tx.connection.execute(text("SELECT value FROM revisions WHERE name='catalog'")).scalar_one()
        self.version = f"{self.index_rev}:{self.rev}:{catalog_rev}"

    def distance(self, a, b):
        return self.dist[self.pos[a] * len(self.ids) + self.pos[b]]

    def rep(self, items):
        return min(items, key=lambda a: (sum(self.distance(a, b) for b in items), a))

    def groups(self, mode):
        threshold = 0.06254200637340546
        step = bisect_right(self.heights, threshold)
        if mode.startswith("step-"):
            try:
                step = int(mode[5:])
            except ValueError:
                step = -1
            if not 0 <= step <= len(self.heights):
                raise PVIError("INVALID_STEP", "粒度已变化，请刷新", 409)
        elif mode != "hdb":
            if mode not in {"fine", "standard", "coarse"}:
                raise PVIError("INVALID_MODE", "未知算法或粒度", 422)
            step = bisect_right(self.heights, threshold * {"fine": 0.85, "standard": 1, "coarse": 1.15}[mode])
        taken = set()
        rows = []

        def add(key, name, items, saved):
            visible = [i for i in items if i in self.assets and i not in taken]
            if visible:
                representative = self.rep(visible)
                rows.append(
                    dict(
                        key=key,
                        name=name,
                        items=visible,
                        rep=representative,
                        saved=saved,
                        distances=[self.distance(representative, i) for i in visible],
                    )
                )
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

    def view(self, mode):
        groups, step = self.groups(mode)
        assigned = {i for g in groups if g["saved"] for i in g["items"]}
        return dict(
            version=self.version,
            faces=[dict(id=i, asset=a) for i, a in self.assets.items()],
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
            selected_group = group["key"] if group["saved"] else uuid4().hex
            if group["saved"]:
                groups[selected_group]["name"] = req.name.strip()
            else:
                groups[selected_group] = dict(name=req.name.strip(), items=group["items"])
        else:
            i = req.face
            if i not in self.assets or any(i in g["items"] for g in groups.values()):
                raise PVIError("MEMBER_CHANGED", "此人物已整理或不可用", 409)
            state["skipped"] = [k for k in state["skipped"] if k != i]
            if req.action == "skip":
                state["skipped"].append(i)
            elif req.action == "stash":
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
