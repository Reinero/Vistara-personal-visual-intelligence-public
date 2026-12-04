import json
from array import array

from sqlalchemy import text


def test_people_groups_order_medoid_and_undo(client, container, monkeypatch):
    ids = ["00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"]
    faces = [ids[0] + "-1", ids[0] + "-2", ids[1] + "-1"]
    with container.store.write() as tx:
        db = tx.connection
        db.execute(
            text(
                "INSERT INTO libraries(library_id,root,root_key,display_name,enabled,revision,created_at) VALUES('l','root','root','sample',1,1,'now')"
            )
        )
        for i, asset in enumerate(ids):
            db.execute(
                text(
                    "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) VALUES(:a,:sha,'PNG',32,32,'now')"
                ),
                dict(a=asset, sha=str(i) * 64),
            )
            db.execute(
                text(
                    "INSERT INTO asset_files(file_id,library_id,normalized_path,asset_id,status) VALUES(:a,'l',:a,:a,'AVAILABLE')"
                ),
                {"a": asset},
            )
            db.execute(text("INSERT OR IGNORE INTO asset_visibility(asset_id) VALUES(:a)"), {"a": asset})
            db.execute(text("INSERT INTO people_scans VALUES(:a,'job')"), {"a": asset})
        for i, ident in enumerate(faces):
            db.execute(
                text("INSERT INTO people_faces VALUES(:i,:id,:a,'[0,0,10,10]',X'01',X'00')"),
                dict(i=i, id=ident, a=ident[:-2]),
            )
        distances = array("f", [0, 0.02, 0.06, 0.02, 0, 0.05, 0.06, 0.05, 0]).tobytes()
        db.execute(
            text("UPDATE people_index SET revision=1,distances=:d,tree=:t,density='[0,0,-1]'"),
            dict(d=distances, t=json.dumps([[0, 1, 0.02, 2], [3, 2, 0.06, 3]])),
        )

    def view(mode):
        return client.get("/api/people", params={"mode": mode}).json()

    def edit(data, key):
        return client.post("/api/people/edit", json=data, headers={"Idempotency-Key": key})

    first = view("standard")
    members = client.get("/api/people", params={"membership_only": True}).json()
    assert members["faces"] == first["faces"]
    assert [g["items"] for g in members["groups"]] == [g["items"] for g in first["groups"]]
    keys = ",".join(g["key"] for g in members["groups"])
    reps = client.get("/api/people/representatives", params={"version": members["version"], "mode": "standard", "keys": keys}).json()
    assert reps == {g["key"]: g["rep"] for g in first["groups"]}
    status = client.get("/api/people/status").json()
    assert set(status) == {"job", "ingest", "published_revision"}
    assert status["published_revision"] == first["published_revision"]
    assert [f["id"] for f in first["faces"]] == faces
    assert first["groups"][0]["rep"] == faces[1]
    group = first["groups"][0]
    actual = dict(zip(group["items"], group["distances"], strict=True))
    assert actual[faces[1]] == 0 < actual[faces[0]] < actual[faces[2]]
    endpoint = "/api/people/groups"
    params = {"mode": "step-0", "limit": 1}
    response = client.get(endpoint, params=params)
    assert response.status_code == 200, response.text
    page = response.json()
    expected = view("step-0")["groups"]
    assert page["groups"] == [dict(key=expected[0]["key"], name=expected[0]["name"],
                                   rep=expected[0]["items"][0], count=len(expected[0]["items"]))]
    cursor = page["next_cursor"]
    assert client.get(endpoint, params=params | {"cursor": cursor}).json()["groups"][0]["key"] == expected[1]["key"]
    assert client.get(endpoint, params=params | {"cursor": cursor, "q": "候选组"}).status_code == 409
    assert not client.get(endpoint, params=params | {"q": "无此分组"}).json()["groups"]
    fine = view("step-1")
    data = dict(
        version=fine["version"],
        action="save-group",
        group=fine["groups"][0]["key"],
        name="演练",
        mode="step-1",
    )
    assert edit(data, "name").status_code == 200
    assert client.get(endpoint, params=params | {"cursor": cursor}).status_code == 409
    results = client.get(endpoint, params={"q": "练"}).json()
    assert len(results["groups"]) == 1 and results["groups"][0]["name"] == "演练"
    assert edit(data, "stale").status_code == 409
    saved = view("hdb")
    assert saved["faces"] == first["faces"] and saved["groups"][0]["items"] == faces[:2]
    assert client.get("/api/people/group-names", params={"q": "练"}).json() == {"items": ["演练"]}
    assert client.get("/api/people/group-names", params={"q": "缺失"}).json() == {"items": []}
    assert view("step-0")["groups"][0] == saved["groups"][0]
    gallery = client.post("/api/browse/assets", json={"group_by": "people"})
    assert gallery.status_code == 200, gallery.text
    grouped = {row["asset_id"]: row["group_label"] for row in gallery.json()["items"]}
    assert grouped[ids[0]] == "演练"
    assert grouped[ids[1]].startswith("候选组 ")
    for key, expected in (("people_desc", ids), ("people_asc", ids[::-1])):
        for grouping in ("none", "people"):
            ordered = client.post("/api/browse/assets", json={"sort_keys": [key], "group_by": grouping})
            assert ordered.status_code == 200, ordered.text
            assert [row["asset_id"] for row in ordered.json()["items"]] == expected
    scope = {"area": "people", "group": saved["groups"][0]["key"],
             "filters": {"sort_keys": ["name_desc"], "group_by": "people"}}
    photos = client.post("/api/browse/gallery-scope", json=scope)
    assert photos.status_code == 200, photos.text
    assert [(row["asset_id"], row["face_count"], row["group_label"]) for row in photos.json()["items"]] == [
        (ids[0], 2, "演练")
    ]
    filtered = {"area": "people", "filters": {"catalog_clauses": [{"field": "name", "value": ids[1]}]}}
    photos = client.post("/api/browse/gallery-scope", json=filtered)
    assert photos.status_code == 200, photos.text
    assert [row["asset_id"] for row in photos.json()["items"]] == ids[1:]
    matches = client.post("/api/browse/gallery-scope", json=filtered | {"match_assets": ids})
    assert matches.json() == {"assets": ids[1:]}
    film = client.post("/api/browse/gallery-scope", json=filtered | {"anchor": ids[1]})
    assert film.json()["filmstrip"] == ids[1:]
    film = client.post("/api/browse/gallery-scope", json=scope | {"anchor": ids[0]})
    assert film.json()["filmstrip"] == ids[:1]
    detail = client.get("/api/people/asset/" + ids[0]).json()
    assert detail["scanned"] and detail["version"] == saved["version"]
    assert detail["faces"] == [
        {"id": face, "group": saved["groups"][0]["key"], "name": "演练"} for face in faces[:2]
    ]
    assert client.get("/api/people/asset/" + ids[1]).json()["faces"] == [
        {"id": faces[2], "group": None, "name": None}
    ]
    around = client.get("/api/people/around/" + ids[0], params={"group": saved["groups"][0]["key"]}).json()
    assert around["filmstrip"] == ids[:1]
    rec = client.get("/api/people", params={"face": faces[-1]}).json()["choices"]
    assert rec[0]["closest"] == faces[1] and rec[0]["key"] == saved["groups"][0]["key"]
    candidate = next(g for g in saved["groups"] if not g["saved"])
    merged = dict(action="merge-group", version=saved["version"], group=candidate["key"],
                  target_group=saved["groups"][0]["key"], mode="hdb")
    assert edit(merged, "merge-group").status_code == 200
    assert edit(merged, "stale-merge-group").status_code == 409
    joined = view("hdb")
    assert joined["groups"][0]["key"] == merged["target_group"]
    assert joined["groups"][0]["name"] == "演练" and joined["groups"][0]["items"] == faces
    assert edit(dict(action="undo", version=joined["version"]), "undo-merge").status_code == 200
    undone = view("hdb")
    assert undone["groups"] == saved["groups"]
    selection = {"version": undone["version"], "assets": ids, "mode": "hdb"}
    preview = client.post("/api/people/organize-photos/preview", json=selection)
    assert preview.json() == {"ambiguous": [{"asset": ids[0], "faces": faces[:2]}]}
    route = "/api/people/organize-photos"
    assert client.post(route, json=selection | {"name": "批量组"},
                       headers={"Idempotency-Key": "ambiguous"}).status_code == 422
    result = client.post(route, json=selection | {"name": "批量组", "choices": {ids[0]: faces[0]}},
                         headers={"Idempotency-Key": "photo-group"})
    assert result.status_code == 200, result.text
    photo_groups = view("hdb")
    assert {g["name"]: g["items"] for g in photo_groups["groups"] if g["saved"]} == {
        "演练": [faces[1]], "批量组": [faces[0], faces[2]],
    }
    batch = next(g for g in photo_groups["groups"] if g["name"] == "批量组")
    remove = f"{route}/remove"
    body = {"version": photo_groups["version"], "assets": ids[:1], "group": batch["key"]}
    single = client.post(remove, json=body, headers={"Idempotency-Key": "remove-one"})
    assert single.status_code == 200, single.text
    assert (single.json()["removed_photos"], single.json()["removed_faces"]) == (1, 1)
    assert client.post(remove, json=body, headers={"Idempotency-Key": "remove-one"}).json() == single.json()
    after_remove = view("hdb")
    assert {g["name"]: g["items"] for g in after_remove["groups"] if g["saved"]} == {
        "演练": [faces[1]], "批量组": [faces[2]],
    }
    assert edit(dict(action="undo", version=after_remove["version"]), "undo-single-remove").status_code == 200
    multi = client.post(remove, json=body | {"version": view("hdb")["version"], "assets": ids},
                        headers={"Idempotency-Key": "remove-batch"})
    assert multi.status_code == 200, multi.text
    assert (multi.json()["removed_photos"], multi.json()["removed_faces"]) == (2, 2)
    after_remove = view("hdb")
    assert [g["items"] for g in after_remove["groups"] if g["saved"]] == [[faces[1]]]
    assert edit(dict(action="undo", version=after_remove["version"]), "undo-batch-remove").status_code == 200
    assert edit(dict(action="undo", version=view("hdb")["version"]), "undo-photos").status_code == 200
    assert edit(dict(action="undo", version=view("hdb")["version"]), "undo").status_code == 200
    assert all(not g["saved"] for g in view("hdb")["groups"])
    from services.api import people

    anchor = "00000000-0000-0000-0000-000000000001"
    path = f"/api/people/around/{anchor}"
    for indexed in (False, True):
        if indexed:
            monkeypatch.setattr(people, "indexed_page_context", lambda tx: (True, "test-index"))
        whole = client.get(path).json()
        assert whole["total_count"] == 2
        expired = client.get(path, params={"group": "removed-group"})
        assert expired.status_code == 200
        assert expired.json()["filmstrip"] == [anchor]
        assert expired.json()["next"] is None
    assert client.get("/api/people").json()["faces"]
    expired = client.get("/api/people", params={"group": "removed-group"})
    assert expired.status_code == 200
    assert expired.json()["faces"] == []
    assert expired.json()["next_after"] is None
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE libraries SET enabled=0"))
    assert view("standard")["faces"] == []
    assert client.get("/api/people/portrait/" + faces[0]).status_code == 404
