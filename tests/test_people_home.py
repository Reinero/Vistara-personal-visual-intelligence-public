import json
from array import array

from sqlalchemy import text


def test_people_groups_order_medoid_and_undo(client, container):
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
    assert [f["id"] for f in first["faces"]] == faces
    assert first["groups"][0]["rep"] == faces[1]
    group = first["groups"][0]
    actual = dict(zip(group["items"], group["distances"], strict=True))
    assert actual[faces[1]] == 0 < actual[faces[0]] < actual[faces[2]]
    fine = view("step-1")
    data = dict(
        version=fine["version"],
        action="save-group",
        group=fine["groups"][0]["key"],
        name="演练",
        mode="step-1",
    )
    assert edit(data, "name").status_code == 200
    assert edit(data, "stale").status_code == 409
    saved = view("hdb")
    assert saved["faces"] == first["faces"] and saved["groups"][0]["items"] == faces[:2]
    assert view("step-0")["groups"][0] == saved["groups"][0]
    rec = client.get("/api/people", params={"face": faces[-1]}).json()["choices"]
    assert rec[0]["closest"] == faces[1] and rec[0]["key"] == saved["groups"][0]["key"]
    assert edit(dict(action="undo", version=saved["version"]), "undo").status_code == 200
    assert all(not g["saved"] for g in view("hdb")["groups"])
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE libraries SET enabled=0"))
    assert view("standard")["faces"] == []
    assert client.get("/api/people/portrait/" + faces[0]).status_code == 404
