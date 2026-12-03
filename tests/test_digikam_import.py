import shutil
import sqlite3
from contextlib import closing
from datetime import datetime

from PIL import Image
from sqlalchemy import text
from test_annotations_api import post
from test_local_browse import setup

from services.worker.main import run_worker


def test_import_reuses_identity_publishes_hierarchical_tags_and_rolls_back(
    container, client, tmp_path, monkeypatch,
):
    root = tmp_path / "library"
    root.mkdir()
    original = root / "old.png"
    Image.new("RGB", (30, 20), "blue").save(original)
    library = setup(container, client, root)
    with container.store.write() as tx:
        aid = tx.connection.execute(text("SELECT asset_id FROM assets")).scalar_one()
        tx.connection.execute(text("INSERT INTO app_state(name,value) VALUES (:key,:value)"),
                              {"key": "collection-automation:" + library["library_id"],
                               "value": '{"auto_tags":true,"auto_people":true}'})
        job_count = tx.connection.execute(text("SELECT count(*) FROM jobs")).scalar_one()
    pending = root / "pending.png"
    Image.new("RGB", (30, 20), "red").save(pending)
    unsupported = root / "animated.gif"
    frame = Image.new("RGB", (30, 20), "white")
    frame.save(unsupported, save_all=True, append_images=[Image.new("RGB", (30, 20), "black")])
    with container.store.write() as tx:
        info = unsupported.stat()
        container.assets.failed_file(tx, library["library_id"], unsupported, "ANIMATED_IMAGE_UNSUPPORTED",
                                     "fixture", stamp=(info.st_size, info.st_mtime_ns))
    database = tmp_path / "digikam4.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript("""
            CREATE TABLE AlbumRoots(id,label,identifier,specificPath);
            CREATE TABLE Albums(id,albumRoot,relativePath);
            CREATE TABLE Images(id,album,name,fileSize,modificationDate,uniqueHash,status,category);
            CREATE TABLE Tags(id,pid,name);
            CREATE TABLE TagProperties(tagid,property);
            CREATE TABLE ImageTags(imageid,tagid);
            CREATE TABLE ImageInformation(imageid,rating);
            CREATE TABLE ImageComments(id,imageid,type,language,author,date,comment);
            INSERT INTO Albums VALUES(1,1,'/');
            INSERT INTO Tags VALUES(1,0,'Subject'),(2,1,'Sky'),(3,0,'Person'),(4,3,'Unknown');
            INSERT INTO TagProperties VALUES(3,'person');
            INSERT INTO ImageTags VALUES(11,2),(11,4),(12,2);
            INSERT INTO ImageInformation VALUES(11,4),(12,0);
            INSERT INTO ImageComments VALUES(1,11,1,'zh-CN','Author','2021-01-01','Source description');
            INSERT INTO ImageComments VALUES(2,11,3,'en',NULL,NULL,'Source title');
            INSERT INTO ImageComments VALUES(3,11,0,NULL,NULL,NULL,'Excluded');
        """)
        db.execute("INSERT INTO AlbumRoots VALUES(1,'Source',?,'/')",
                   ("volumeid:?path=" + root.as_posix(),))
        for i, path in enumerate((original, pending, unsupported), 11):
            s = path.stat()
            modified = datetime.fromtimestamp(s.st_mtime_ns // 1_000_000 / 1_000).isoformat()
            db.execute("INSERT INTO Images VALUES(?,1,?,?,?,'unused',1,1)",
                       (i, path.name, s.st_size, modified))
    monkeypatch.setattr("pvi_core.workflows.digikam_import.detect_digikam", lambda **_: (database, "config"))

    def no_original(*args, **kwargs):
        raise AssertionError("Import tried to read original pixels")

    stream = container.assets.files.stream_source
    monkeypatch.setattr(container.assets.files, "stream_source", no_original)
    path = "/api/collections/digikam/import"
    view = client.get(path).json()
    assert [c["mode"] for c in view["choices"]] == ["update"]
    payload = {"preview": view["preview"], "root_id": 1, "library_id": library["library_id"]}
    result = post(client, path, payload, status=202)
    run_worker(container, once=True)
    with container.store.read() as tx:
        job = container.jobs.get(tx, result["job_id"])
        assert job["state"] == "SUCCEEDED", job
        assert job["checkpoint"]["reused"] == 1 and job["checkpoint"]["new"] == 1
        assert job["checkpoint"]["recorded_unreadable"] == 1
        assert tx.connection.execute(text("SELECT count(*) FROM digikam_catalog_files")).scalar_one() == 1
        assert tx.connection.execute(text("SELECT count(*) FROM jobs")).scalar_one() == job_count + 1
        revision = container.store.revision(tx)
    repeat = post(client, path, payload, status=202)
    run_worker(container, once=True)
    with container.store.read() as tx:
        receipt = container.jobs.get(tx, repeat["job_id"])
        assert receipt["state"] == "SUCCEEDED", receipt
        assert receipt["checkpoint"]["hashed"] == 0
        assert container.store.revision(tx) == revision
    assert [i["label"] for i in client.get(path + "/labels").json()["items"]] == ["Subject/Sky"]
    refused = client.post(path + "/" + library["library_id"] + "/picture",
                          json={"path": str(unsupported)}, headers={"Idempotency-Key": "recorded-failure-test"})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "DIGIKAM_ALREADY_RECORDED"
    query = {"filters": {"catalog_clauses": [{"field": "digikam", "value": "Subject/Sky"}]}}
    response = client.post("/api/browse/home?explanations=false", json=query)
    assert response.status_code == 200, response.text
    assert [row["asset_id"] for row in response.json()["items"]] == [aid]
    feedback = f"/api/assets/{aid}/feedback"
    organization = f"/api/assets/{aid}/organization"
    browse = "/api/browse/home?explanations=false"
    state = client.get(feedback).json()
    assert (state["rating"], state["rating_origin"], state["favorite"]) == (4, "digikam", False)
    effective = {"filters": {"catalog_clauses": [{"field": "score", "value": ">=4"}], "sort": "rating_desc"}}
    assert [row["rating"] for row in client.post(browse, json=effective).json()["items"]] == [4]
    personal = "/api/browse/personal?view=rated"
    assert [row["rating"] for row in client.get(personal).json()["items"]] == [4]
    local = post(client, organization, {"expected_revision": 0, "note": "Personal note", "favorite": True})
    state = post(client, feedback, {"expected_revision": local["revision"], "rating": 2})
    assert (state["rating"], state["rating_origin"], state["favorite"]) == (2, "pvi", True)
    assert client.post(browse, json=effective).json()["items"] == []
    state = post(client, feedback, {"expected_revision": state["revision"], "rating": None})
    assert state["rating"] is None and state["rating_origin"] == "cleared" and state["favorite"]
    assert client.get(personal).json()["items"] == []
    state = post(client, feedback, {"expected_revision": state["revision"], "favorite": False})
    assert state["rating_origin"] == "cleared" and not state["favorite"]
    state = post(client, feedback, {"expected_revision": state["revision"], "inherit_rating": True})
    assert state["rating"] == 4 and not state["favorite"]
    manual = post(client, feedback, {"expected_revision": state["revision"], "rating": 2, "favorite": True})
    comments = client.get(f"/api/assets/{aid}/file-actions").json()["digikam_comments"]
    assert [item["body"] for item in comments] == ["Source title", "Source description"]
    assert comments[1]["language"] == "zh-CN" and comments[1]["author"] == "Author"
    assert client.get(organization).json()["note"] == "Personal note"
    assert client.get(f"/api/assets/{aid}").json()["digikam_ratings"] == [4]
    ratings = {"filters": {"catalog_clauses": [{"field": "digikam_rating", "value": ">=4"}]}}
    assert [row["asset_id"] for row in client.post("/api/browse/home", json=ratings).json()["items"]] == [aid]
    reads = []

    def track(path, *args, **kwargs):
        reads.append(path)
        return stream(path, *args, **kwargs)

    monkeypatch.setattr(container.assets.files, "stream_source", track)
    renamed = root / "renamed.png"
    original.rename(renamed)
    added = root / "added.png"
    Image.new("RGB", (30, 20), "green").save(added)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE Images SET name=? WHERE id=11", (renamed.name,))
        stamp = added.stat()
        modified = datetime.fromtimestamp(stamp.st_mtime_ns // 1_000_000 / 1_000).isoformat()
        db.execute("INSERT INTO Images VALUES(14,1,?,?,?,'new',1,1)", (added.name, stamp.st_size, modified))
        db.execute("DELETE FROM ImageTags WHERE imageid=11 AND tagid=2")
        db.execute("INSERT INTO ImageTags VALUES(14,2)")
        db.execute("UPDATE ImageInformation SET rating=5 WHERE imageid=11")
        db.execute("UPDATE ImageComments SET comment='Updated description' WHERE id=1")
        db.execute("DELETE FROM ImageComments WHERE id=2")
    result = post(client, path, {**payload, "preview": client.get(path).json()["preview"]}, status=202)
    run_worker(container, once=True)
    with container.store.read() as tx:
        job = container.jobs.get(tx, result["job_id"])
        assert job["state"] == "SUCCEEDED", job
        assert job["checkpoint"]["verified_aliases"] == job["checkpoint"]["hashed"] == 1
        assert job["checkpoint"]["new"] == 2
        assert tx.connection.execute(text("SELECT count(*) FROM assets")).scalar_one() == 1
        assert tx.connection.execute(text("SELECT asset_id FROM digikam_import_assets")).scalar_one() == aid
    assert reads == [renamed]
    assert client.post(browse, json=query).json()["items"] == []
    assert client.get(f"/api/assets/{aid}").json()["digikam_ratings"] == [5]
    assert client.get(feedback).json() == manual | {"digikam_ratings": [5]}
    assert [row["body"] for row in client.get(f"/api/assets/{aid}/file-actions").json()["digikam_comments"]] == [
        "Updated description",
    ]
    post(client, path + "/" + library["library_id"] + "/picture", {"path": str(added)}, status=202)
    run_worker(container, once=True)
    run_worker(container, once=True)
    found = client.post(browse, json=query).json()["items"]
    assert len(found) == 1 and found[0]["asset_id"] != aid
    with container.store.read() as tx:
        assert not tx.connection.execute(text("""SELECT 1 FROM jobs
            WHERE kind IN ('people.scan','workflows.tags.predict','workflows.collection_followup')""")).scalar()
    post(client, path + "/" + library["library_id"] + "/remove", {})
    assert client.post("/api/browse/home?explanations=false", json=query).json()["items"] == []
    assert client.get(f"/api/assets/{aid}/feedback").json()["rating"] == 2
    assert client.get(feedback).json()["favorite"]
    assert client.get(f"/api/assets/{aid}").json()["digikam_ratings"] == []
    assert client.get(f"/api/assets/{aid}/file-actions").json()["digikam_comments"] == []
    assert client.get(organization).json()["note"] == "Personal note"
    with container.store.read() as tx:
        assert aid in tx.connection.execute(text("SELECT asset_id FROM assets")).scalars().all()
    another = tmp_path / "another"
    another.mkdir()
    copy = another / renamed.name
    shutil.copy2(renamed, copy)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO AlbumRoots VALUES(2,'Other',?,'/')",
                   ("volumeid:?path=" + another.as_posix(),))
        db.execute("INSERT INTO Albums VALUES(2,2,'/')")
        db.execute("""INSERT INTO Images SELECT 13,2,name,fileSize,modificationDate,uniqueHash,status,category
                      FROM Images WHERE id=11""")
        db.execute("INSERT INTO ImageInformation VALUES(13,3)")
    result = post(client, path, {"preview": client.get(path).json()["preview"], "root_id": 2}, status=202)
    run_worker(container, once=True)
    with container.store.read() as tx:
        receipt = container.jobs.get(tx, result["job_id"])
        assert receipt["state"] == "SUCCEEDED", receipt
        assert receipt["checkpoint"]["verified_aliases"] == 1
        assert tx.connection.execute(text("SELECT count(*) FROM assets")).scalar_one() == 2
        assert tx.connection.execute(text("SELECT asset_id FROM digikam_import_assets")).scalar_one() == aid
    result = post(client, path, {**payload, "preview": client.get(path).json()["preview"]}, status=202)
    run_worker(container, once=True)
    with container.store.read() as tx:
        receipt = container.jobs.get(tx, result["job_id"])
        assert receipt["state"] == "SUCCEEDED", receipt
    state = client.get(feedback).json()
    assert state["rating"] == 2 and state["digikam_ratings"] == [5, 3]
    state = post(client, feedback, {"expected_revision": state["revision"], "inherit_rating": True})
    assert state["rating"] is None and state["rating_origin"] == "conflict"
    assert client.post(browse, json=effective).json()["items"] == []
