"""Authenticated gallery people observations, scans and reversible organization."""

import json
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID, uuid4

from fastapi import Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import Field, field_validator
from sqlalchemy import bindparam, text

from pvi_core.assets.scope_types import relative_path
from pvi_core.kernel.navigation import film_neighbors, film_window
from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import ELIGIBLE, PeopleCandidates, parse_pointer
from pvi_core.people.catalog import (
    VISIBLE,
    VISIBLE_FILE_ROWS,
    Catalog,
    asset_faces,
    current,
    edit_face_assignment,
    face_state,
    gallery_revision,
    restrict_state,
    save_edit,
    version_stamp,
    visible_face_edit,
)
from pvi_core.people.distances import graph_metadata, layout, observation_layout
from pvi_core.people.exact_portraits import ExactGroupPortraits
from pvi_core.platform.config import StrictModel
from services.worker.people_scan import runtime


class Album(StrictModel):
    library: str
    directory: str = ""
    _path = field_validator("directory")(relative_path)


class Scan(StrictModel):
    library: str | None = None
    max_new: int | None = Field(default=None, ge=1, le=10000)
    scopes: list[Album] | None = Field(default=None, min_length=1, max_length=200)


class Import(StrictModel):
    preparation_id: str
    expected_revision: int
    manifest_hash: str = Field(pattern="^[0-9a-f]{64}$")


class Edit(StrictModel):
    version: str
    action: Literal["save-group", "save-candidates", "assign", "unassign", "skip", "stash", "merge", "merge-group", "undo"]
    face: str = ""
    group: str = ""
    target_group: str = ""
    name: str = Field(default="", max_length=120)
    mode: str = "standard"
    members: list[str] = Field(default_factory=list, max_length=33)


class PhotoGroupSelection(StrictModel):
    version: str
    mode: str = "standard"
    group: str = ""
    assets: list[UUID] = Field(min_length=1, max_length=10000)


class PhotoGroupEdit(PhotoGroupSelection):
    name: str = Field(default="", max_length=120)
    target_group: str = Field(default="", max_length=128)
    choices: dict[UUID, str] = Field(default_factory=dict, max_length=10000)


PEOPLE_PAGE = 96


def indexed_page_context(tx):
    sql = tx.connection
    raw = sql.execute(text("SELECT value FROM app_state WHERE name='people_ann_active'")).scalar()
    if raw is None:
        return False, None
    observed, count = observation_layout(sql.connection.driver_connection)
    revision = sql.execute(text("SELECT revision FROM people_index")).scalar_one()
    if layout(tx)[2] == observed == count or graph_metadata(tx):
        return True, None
    try:
        generation = parse_pointer(raw)["generation"]
    except (TypeError, ValueError) as exc:
        raise PVIError("PEOPLE_INDEX_INVALID", "候选索引无法读取，请重建。", 409) from exc
    catalog = sql.execute(text("SELECT value FROM revisions WHERE name='catalog'")).scalar_one()
    watermark = sql.execute(text("SELECT COALESCE(max(seq),0) FROM people_face_changes")).scalar_one()
    edits = sql.execute(text("SELECT COALESCE(max(rev),0) FROM people_edits")).scalar_one()
    return True, f"{generation}:{revision}:{catalog}:{watermark}:{edits}"


def indexed_people_view(tx, version, after, face, group=""):
    sql = tx.connection
    if face:
        eligible = sql.execute(
            text(f"SELECT 1 FROM people_faces p WHERE p.id=:face AND {ELIGIBLE}"), {"face": face}
        ).scalar()
        if eligible is None:
            raise PVIError("NOT_FOUND", "人物已不可用", 404)
        _, state, _ = current(tx)
        saved = next(
            (
                dict(key=key, name=group["name"], size=len(group["items"]))
                for key, group in state["groups"].items()
                if face in group["items"]
            ),
            None,
        )
        return {"version": version, "choices": [], "candidate_index_available": True, "saved_group": saved}
    _, state, previous = current(tx)
    selected = state["groups"].get(group)
    scope = "AND p.id IN (SELECT value FROM json_each(:members))" if group else ""
    rows = sql.execute(
        text(
            f"SELECT p.position,p.id,p.asset_id,a.format FROM people_faces p JOIN assets a ON a.asset_id=p.asset_id "
            f"WHERE p.position>:after AND {ELIGIBLE} {scope} "
            "ORDER BY p.position LIMIT :limit"
        ),
        {"after": after, "limit": PEOPLE_PAGE + 1, "members": json.dumps(selected["items"]) if selected else "[]"},
    ).all()
    page = rows[:PEOPLE_PAGE]
    visible = {row.id for row in page}
    assignments = {
        face: {"key": key, "name": item["name"]}
        for key, item in state["groups"].items()
        for face in item["items"]
        if face in visible
    }
    return {
        "version": version,
        "indexed_page": True,
        "after": after,
        "next_after": page[-1].position if len(rows) > PEOPLE_PAGE else None,
        "faces": [
            {"id": row.id, "asset": row.asset_id, "format": row.format, "assignment": assignments.get(row.id)}
            for row in page
        ],
        "suggestions": sorted({item["name"] for item in state["groups"].values() if item["name"]})[:200],
        "saved_groups": [
            dict(key=key, name=item["name"], saved=True, size=len(item["items"]))
            for key, item in state["groups"].items()
        ],
        "groups": ([dict(key=group, name=selected["name"], items=[row.id for row in page],
                         saved=True, rep=page[0].id if page else None)] if selected else []),
        "step": 0,
        "steps": 0,
        "canUndo": previous is not None and previous >= 0,
        "pending": [],
        "skipped": [face for face in state["skipped"] if face in visible],
    }


def edit_indexed_people(tx, req, version):
    if req.version != version:
        raise PVIError("REVISION_CONFLICT", "图库或整理组已变化，请刷新重试", 409)
    sql = tx.connection
    revision, state, prior = current(tx)
    previous, group = revision, None
    if req.action == "undo":
        if prior < 0:
            raise PVIError("NO_UNDO", "没有可撤销的整理", 409)
        state, previous = {"groups": {}, "skipped": []}, -1
        if prior:
            row = sql.execute(
                text("SELECT state,previous FROM people_edits WHERE rev=:r"), {"r": prior}
            ).one()
            old = json.loads(row.state)
            ids = [*old["skipped"], *(i for item in old["groups"].values() for i in item["items"])]
            existing = set(
                sql.execute(
                    text("SELECT id FROM people_faces WHERE id IN (SELECT value FROM json_each(:ids))"),
                    {"ids": json.dumps(ids)},
                ).scalars()
            )
            state, previous = restrict_state(old, existing), row.previous
    elif req.action in {"assign", "unassign", "skip"}:
        if sql.execute(
            text(f"SELECT 1 FROM people_faces p WHERE p.id=:face AND {ELIGIBLE}"), {"face": req.face}
        ).scalar() is None:
            raise PVIError("MEMBER_CHANGED", "此人物已不可用", 409)
        group, changed = edit_face_assignment(state, req)
        if not changed:
            return {"revision": revision, "group": group, "version": version}
    elif req.action == "save-group" and req.group in state["groups"] and req.name.strip():
        group = req.group
        state["groups"][group]["name"] = req.name.strip()
    elif req.action == "save-candidates" and req.face in req.members and req.name.strip():
        members = set(req.members)
        selection = text(f"SELECT p.id FROM people_faces p WHERE p.id IN :ids AND {ELIGIBLE}")
        selection = selection.bindparams(bindparam("ids", expanding=True))
        visible = set(sql.execute(selection, {"ids": req.members}).scalars())
        if (
            len(members) != len(req.members)
            or members != visible
            or any(members.intersection(item["items"]) for item in state["groups"].values())
        ):
            raise PVIError("MEMBER_CHANGED", "候选已整理或不可用，请重新选择。", 409)
        group = uuid4().hex
        state["groups"][group] = {"name": req.name.strip(), "items": req.members}
        state["skipped"] = [i for i in state["skipped"] if i not in members]
    else:
        raise PVIError("GROUP_INVALID", "请选择可用人物并填写组名。", 422)
    sql.execute(
        text("INSERT INTO people_edits VALUES(:rev,:state,:previous)"),
        {"rev": revision + 1, "state": json.dumps(state, ensure_ascii=False), "previous": previous},
    )
    return {"revision": revision + 1, "group": group, "version": indexed_page_context(tx)[1]}


def selected_photo_faces(tx, body, *, saved_only=False):
    _, indexed_version = indexed_page_context(tx)
    revision, state, _, version = face_state(tx)
    if body.version != (indexed_version or version):
        raise PVIError("REVISION_CONFLICT", "图库或整理组已变化，请重新选择。", 409)
    assets = [str(asset) for asset in body.assets]
    if len(set(assets)) != len(assets):
        raise PVIError("GROUP_INVALID", "所选原图有重复项。", 422)
    source = None
    if saved_only and not body.group:
        raise PVIError("GROUP_INVALID", "请选择已保存的人物组。", 422)
    if body.group:
        source = state["groups"].get(body.group)
        if source is None and not indexed_version and not saved_only:
            source = next((g for g in Catalog(tx, membership_only=True).groups(body.mode, portraits=False)[0]
                           if g["key"] == body.group), None)
        if source is None:
            raise PVIError("GROUP_CHANGED", "原人物组已经变化。", 409)
    scope = set(source["items"]) if source else None
    faces = defaultdict(list)
    for asset, face in tx.connection.execute(text(f"""
        SELECT p.asset_id,p.id FROM people_faces p
        WHERE p.asset_id IN (SELECT value FROM json_each(:assets)) AND {ELIGIBLE}
        ORDER BY p.position
    """), {"assets": json.dumps(assets)}):
        if scope is None or face in scope:
            faces[asset].append(face)
    if any(not faces[asset] for asset in assets):
        raise PVIError("MEMBER_CHANGED", "所选原图或组内人脸已不可用。", 409)
    return revision, state, faces, scope is not None


def edit_photo_groups(tx, body):
    revision, state, faces, scoped = selected_photo_faces(tx, body)
    selected_choices = {str(asset): face for asset, face in body.choices.items()}
    ambiguous = {asset for asset, candidates in faces.items() if len(candidates) > 1 and not scoped}
    if set(selected_choices) != ambiguous or any(face not in faces[asset] for asset, face in selected_choices.items()):
        raise PVIError("FACE_CHOICE_REQUIRED", "含多张人脸的原图需要先选定要归类的人脸。", 422)
    members = [face for asset, candidates in faces.items()
               for face in ([selected_choices[asset]] if asset in ambiguous else candidates)]
    group = body.target_group
    groups = state["groups"]
    name = body.name.strip()
    if bool(group) == bool(name):
        raise PVIError("GROUP_INVALID", "请选择目标人物组或填写组名。", 422)
    if group and group not in groups:
        raise PVIError("GROUP_CHANGED", "目标人物组已变化。", 409)
    if not group:
        group = next((key for key, item in groups.items() if item["name"] == name), None)
        if group is None:
            group = uuid4().hex
            groups[group] = {"name": name, "items": []}
    target = groups[group]["items"]
    selected = set(members)
    present = set(target)
    if selected <= present and selected.isdisjoint(state["skipped"]):
        return {"revision": revision, "group": group}
    for key, item in list(groups.items()):
        if key != group:
            item["items"] = [face for face in item["items"] if face not in selected]
            if not item["items"]:
                del groups[key]
    target.extend(face for face in members if face not in present)
    state["skipped"] = [face for face in state["skipped"] if face not in selected]
    return save_edit(tx, revision + 1, state, revision, group)


def remove_photo_group_members(tx, body):
    revision, state, faces, _ = selected_photo_faces(tx, body, saved_only=True)
    removed = {face for items in faces.values() for face in items}
    group = state["groups"][body.group]
    group["items"] = [face for face in group["items"] if face not in removed]
    remaining = body.group if group["items"] else None
    if remaining is None:
        del state["groups"][body.group]
    state["skipped"] = [face for face in state["skipped"] if face not in removed]
    result = save_edit(tx, revision + 1, state, revision, remaining)
    return result | {"removed_faces": len(removed), "removed_photos": len(body.assets)}


def register_people(app, c, mutate):
    from services.api.people_expansion import register_expansion
    from services.api.people_newcomers import register_newcomers

    candidates = PeopleCandidates(c.settings.data_dir)
    exact_view_lock = Lock()
    exact_view_cache = None
    group_page_cache = None
    exact_portraits = ExactGroupPortraits()

    def exact_view(tx, mode):
        nonlocal exact_view_cache
        key = (mode, *gallery_revision(tx), c.store.revision(tx), c.store.revision(tx, "asset_user"))
        with exact_view_lock:
            if exact_view_cache is None or exact_view_cache[0] != key:
                catalog = Catalog(tx, membership_only=True)
                exact_view_cache = (key, catalog.view(mode, portraits=lambda groups: exact_portraits.apply(tx, catalog, groups)))
            return dict(exact_view_cache[1])
    register_newcomers(app, c, mutate, candidates, indexed_page_context)
    register_expansion(app, c, mutate, candidates, indexed_page_context)

    @app.post("/api/people/organize-photos/preview")
    def preview_photo_groups(body: PhotoGroupSelection):
        with c.store.read() as tx:
            _, _, faces, scoped = selected_photo_faces(tx, body)
        return {"ambiguous": [{"asset": asset, "faces": members} for asset, members in faces.items()
                              if not scoped and len(members) > 1]}

    @app.post("/api/people/organize-photos")
    def organize_photos(body: PhotoGroupEdit, request: Request):
        return mutate(request, lambda tx: (200, edit_photo_groups(tx, body)))

    @app.post("/api/people/organize-photos/remove")
    def remove_photos(body: PhotoGroupSelection, request: Request):
        return mutate(request, lambda tx: (200, remove_photo_group_members(tx, body)))

    @app.get("/api/people/group-names")
    def group_names(q: str = Query(min_length=1, max_length=120), identities: bool = False):
        query = q.strip().casefold()
        if not query:
            return {"items": []}
        with c.store.read() as tx:
            _, state, _ = current(tx)
            if identities:
                hits = [{"key": key, "name": item["name"]} for key, item in state["groups"].items()
                        if item["name"] and query in item["name"].casefold()]
                return {"items": sorted(hits, key=lambda g: (
                    not g["name"].casefold().startswith(query), g["name"].casefold(), g["key"]
                ))[:20]}
            names = {item["name"] for item in state["groups"].values()
                     if item["name"] and query in item["name"].casefold()}
        return {"items": sorted(names, key=lambda name: (not name.casefold().startswith(query), name.casefold()))[:20]}

    @app.get("/api/people/neighbors")
    def neighbors(face: str = Query(min_length=1, max_length=256), limit: int = Query(32, ge=1, le=100)):
        with c.store.read() as tx:
            return candidates.search(tx, face, limit)

    @app.get("/api/people/groups")
    def group_page(
        mode: str = Query("standard", max_length=32),
        q: str = Query("", max_length=128),
        cursor: str = Query("", max_length=96),
        selected: str = Query("", max_length=128),
        limit: int = Query(24, ge=1, le=24),
    ):
        nonlocal group_page_cache
        query = q.strip().casefold()
        with c.store.read() as tx:
            _, indexed_version = indexed_page_context(tx)
            indexed_page = bool(indexed_version)
            index, edits = gallery_revision(tx)
            grouping = (index, edits, c.store.revision(tx), c.store.revision(tx, "asset_user"))
            version = indexed_version if indexed_page else version_stamp(tx, index, edits)
            scope = sha256(json.dumps([version, grouping, mode, query]).encode()).hexdigest()
            offset = 0
            if cursor:
                stamp, _, position = cursor.partition(".")
                if stamp != scope or not position.isascii() or not position.isdecimal():
                    raise PVIError("PEOPLE_GROUP_CURSOR_STALE", "人物分组有变，正在重新读取。", 409)
                offset = int(position)
            groups, step, steps = [], 0, 0
            if not indexed_page:
                with exact_view_lock:
                    key = (mode, *grouping)
                    if group_page_cache and group_page_cache[0] == key:
                        _, groups, step, steps = group_page_cache
                    else:
                        catalog = Catalog(tx, membership_only=True)
                        groups, step = catalog.groups(mode, portraits=False)
                        steps = len(catalog.heights)
                        group_page_cache = key, groups, step, steps
                    matches = [group for group in groups if query in (
                        group["name"] or "候选组 " + group["key"]
                    ).casefold()]
                    page = matches[offset:offset + limit]
            else:
                page, matches = [], []
            return {
                "version": version, "indexed_page": indexed_page, "step": step, "steps": steps,
                "selected_present": not selected or any(group["key"] == selected for group in groups),
                # Selector portraits use the first visible member. Exact medoids belong to the workbench.
                "groups": [dict(key=g["key"], name=g["name"], rep=g["items"][0], count=len(g["items"])) for g in page],
                "next_cursor": f"{scope}.{offset + limit}" if offset + limit < len(matches) else None,
            }

    def scan_status(tx):
        row = tx.connection.execute(text("""
            SELECT job_id,state,checkpoint_json,error_json FROM jobs
            WHERE kind='people.scan' ORDER BY created_at DESC,job_id DESC LIMIT 1
        """)).first()
        batch = tx.connection.execute(text("""
            SELECT b.batch_id, b.state, j.state FROM people_imports p
            JOIN ingest_batches b USING(batch_id)
            LEFT JOIN ingest_attempts a ON a.attempt_id=b.current_attempt_id
            LEFT JOIN jobs j ON j.job_id=a.job_id ORDER BY p.rowid DESC LIMIT 1
        """)).first()
        ingest = None
        if batch:
            identity, state, job_state = batch
            if job_state in {"RUNNING", "QUEUED"}:
                state = job_state
            elif state not in {"SUCCEEDED", "FAILED", "PARTIAL", "CANCELLED"}:
                state = c.scoped_ingest.summary(tx, identity)["ingest_state"]
            ingest = {"id": identity, "state": state}
        return {
            "job": dict(id=row[0], state=row[1], counts=json.loads(row[2] or "{}"),
                        error=json.loads(row[3]) if row[3] else None) if row else None,
            "ingest": ingest,
            "published_revision": gallery_revision(tx),
        }

    @app.get("/api/people/representatives")
    def representatives(mode: str, version: str, keys: str = Query(max_length=8192)):
        wanted = set(keys.split(","))
        if len(wanted) > 64:
            raise PVIError("PEOPLE_GROUP_LIMIT", "分组请求过大", 422)
        with c.store.read() as tx:
            index_rev, edits = gallery_revision(tx)
            if version_stamp(tx, index_rev, edits) != version:
                raise PVIError("PEOPLE_GROUP_CHANGED", "分组已更新", 409)
            groups = exact_view(tx, mode)["groups"]
            return {g["key"]: g["rep"] for g in groups if g["key"] in wanted}

    @app.get("/api/people/status")
    def people_status():
        with c.store.read() as tx:
            return scan_status(tx)

    @app.get("/api/people")
    def view(
        mode: str = "standard",
        membership_only: bool = False,
        face: str = "",
        group: str = "",
        after: int = Query(-1, ge=-1),
        page_version: str = Query("", max_length=160),
    ):
        with c.store.read() as tx:
            indexed, version = indexed_page_context(tx)
            if version:
                out = indexed_people_view(tx, version, after if page_version == version else -1, face, group)
                if face:
                    return out
            else:
                if face:
                    data = Catalog(tx)
                    return dict(
                        version=data.version,
                        choices=data.recommendations(face),
                        candidate_index_available=indexed,
                    )
                if membership_only:
                    catalog = Catalog(tx, membership_only=True)
                    out = catalog.view(mode, portraits=lambda groups: None)
                    out["membership_only"] = True
                else:
                    out = exact_view(tx, mode)
            out.update(scan_status(tx))
            if out["job"]:
                latest = out["job"]["id"]
                out["batch"] = []
                if out["pending"]:
                    ids = set(
                        tx.connection.execute(
                            text("SELECT asset_id FROM people_scans WHERE job_id=:j"), {"j": latest}
                        ).scalars()
                    )
                    pending = set(out["pending"])
                    out["batch"] = [row["id"] for row in out["faces"]
                                    if row["id"] in pending and row["asset"] in ids]
            else:
                out.update(job=None, batch=[])
            return out

    @app.get("/api/people/asset/{asset_id}")
    def for_asset(asset_id: UUID):
        with c.store.read() as tx:
            _, version = indexed_page_context(tx)
            return asset_faces(tx, str(asset_id), version)

    @app.get("/api/people/around/{asset_id}")
    def around(asset_id: UUID, mode: str = "standard", group: str = ""):
        anchor = str(asset_id)
        with c.store.read() as tx:
            _, version = indexed_page_context(tx)
            if not version:
                return Catalog(tx, membership_only=True).around(mode, group, anchor)
            _, state, _ = current(tx)
            selected = state["groups"].get(group)
            scope = "AND p.id IN (SELECT value FROM json_each(:members))" if group else ""
            ordered = f"""
                WITH ordered AS (
                    SELECT p.asset_id, row_number() OVER (ORDER BY min(p.position))-1 AS position,
                           count(*) OVER () AS total
                    FROM people_faces p WHERE {ELIGIBLE} {scope} GROUP BY p.asset_id
                )
            """
            args = {"anchor": anchor, "members": json.dumps(selected["items"]) if selected else "[]"}
            found = tx.connection.execute(
                text(ordered + "SELECT position,total FROM ordered WHERE asset_id=:anchor"), args
            ).first()
            if not found:
                return film_neighbors([anchor], 0, 1, 0)
            start, count = film_window(found.total, found.position)
            ids = tx.connection.execute(
                text(ordered + "SELECT asset_id FROM ordered ORDER BY position LIMIT :count OFFSET :start"),
                args | {"start": start, "count": count},
            ).scalars().all()
            return film_neighbors(ids, found.position, found.total, start)

    @app.get("/api/people/portrait/{face}")
    def portrait(face: str):
        with c.store.read() as tx:
            raw = tx.connection.execute(
                text(
                    f"SELECT p.portrait FROM people_faces p WHERE p.id=:id "
                    f"AND EXISTS(SELECT 1 {VISIBLE_FILE_ROWS} AND f.asset_id=p.asset_id)"
                ),
                {"id": face},
            ).scalar()
            if raw is None:
                raise PVIError("NOT_FOUND", "人物不可用", 404)
            return Response(raw, media_type="image/jpeg")

    @app.post("/api/people/scan")
    def scan(body: Scan, request: Request):
        runtime()

        def action(tx):
            selected = set()
            scopes = body.scopes or ([Album(library=body.library)] if body.library else [])
            for scope in scopes:
                lib = c.assets.library(tx, scope.library)
                prefix = (Path(lib["root"]) / scope.directory).as_posix().rstrip("/") + "/"
                clause = """ AND f.library_id=:lib AND
                    substr(pvi_casefold(replace(f.normalized_path,char(92),'/')),1,length(:prefix))=:prefix"""
                selected.update(
                    tx.connection.execute(
                        text(VISIBLE + clause), {"lib": scope.library, "prefix": prefix.casefold()}
                    ).scalars()
                )
            ids = sorted(selected if scopes else tx.connection.execute(text(VISIBLE)).scalars())
            if not ids:
                raise PVIError("NO_ASSETS", "请先加入图库原图。", 422)
            if body.max_new is not None:
                seen = set(tx.connection.execute(text("SELECT asset_id FROM people_scans")).scalars())
                ids = [aid for aid in ids if aid not in seen][: body.max_new]
            job = c.jobs.submit_people(tx, {"assets": ids})
            return 202, {"job_id": job["job_id"]}

        return mutate(request, action)

    @app.get("/api/people/preflight/{identity}")
    def preflight(identity: str):
        with c.store.read() as tx:
            prep = c.scopes.preparation(tx, identity)
            ready = c.scopes.get(tx, identity)
            if ready["state"] != "READY":
                return {"state": ready["state"], "error": ready.get("error")}
            manifest = c.scopes.manifest(prep)
            hashes = {r["sha256"] for r in manifest["items"]}
            known = set(
                tx.connection.execute(
                    text(
                        "SELECT sha256 FROM assets JOIN people_scans USING(asset_id) "
                        "WHERE sha256 IN (SELECT value FROM json_each(:hashes))"
                    ),
                    {"hashes": json.dumps(sorted(hashes))},
                ).scalars()
            )
            fresh = hashes - known
            return dict(
                state="READY",
                new=len(fresh),
                duplicate=len(manifest["items"]) - len(fresh),
                counts=ready["counts"],
                revision=prep["revision"],
                manifest_hash=prep["manifest_hash"],
            )

    @app.post("/api/people/import")
    def import_images(body: Import, request: Request):
        runtime()
        key = request.headers.get("idempotency-key", "")
        replay = c.store.replay(request.method, request.url.path, key, request.state.payload)
        if replay:
            return JSONResponse(replay[1], status_code=replay[0])
        manifest = c.scoped_ingest.validated(body.preparation_id)

        def action(tx):
            result = c.scopes.accept(
                tx, body.preparation_id, body.expected_revision, body.manifest_hash, manifest
            )
            tx.connection.execute(text("INSERT INTO people_imports VALUES(:id)"), {"id": result["batch_id"]})
            return 202, result

        return mutate(request, action)

    @app.post("/api/people/edit")
    def edit(body: Edit, request: Request):
        def action(tx):
            _, version = indexed_page_context(tx)
            if version:
                return 200, edit_indexed_people(tx, body, version)
            if body.action == "save-candidates":
                raise PVIError("GROUP_INVALID", "当前视图使用原有人物组操作。", 422)
            if body.action in {"assign", "unassign", "skip"}:
                return 200, visible_face_edit(tx, body)
            return 200, Catalog(tx, membership_only=body.action == "merge-group").edit(tx, body)

        return mutate(request, action)
