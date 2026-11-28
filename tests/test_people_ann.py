from array import array
from uuid import uuid4

import pytest
from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.people.ann import DIM, MappedInvertedFile, PeopleCandidates, _write_ivf, build_candidates
from pvi_core.people.retirement import remove_observations


def seed_face(tx, i, x, y):
    asset = f"00000000-0000-0000-0000-{i + 1:012}"
    face = asset + "-1"
    db = tx.connection
    db.execute(
        text(
            "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) VALUES(:a,:sha,'PNG',32,32,'now')"
        ),
        {"a": asset, "sha": f"{i:064x}"},
    )
    db.execute(
        text(
            "INSERT INTO asset_files(file_id,library_id,normalized_path,asset_id,status) "
            "VALUES(:a,'test',:a,:a,'AVAILABLE')"
        ),
        {"a": asset},
    )
    db.execute(text("INSERT INTO people_scans VALUES(:a,'test')"), {"a": asset})
    db.execute(text("INSERT INTO asset_visibility(asset_id,hidden) VALUES(:a,0)"), {"a": asset})
    vector = array("f", [x, y] + [0] * 766)
    db.execute(
        text("INSERT INTO people_faces VALUES(:p,:f,:a,'[0,0,1,1]',X'01',:v)"),
        {"p": i, "f": face, "a": asset, "v": vector.tobytes()},
    )
    return asset, face


def test_mapped_inverted_lists_match_faiss(tmp_path):
    faiss = pytest.importorskip("faiss")
    np = pytest.importorskip("numpy")
    faiss.omp_set_num_threads(2)
    vectors = np.random.default_rng(26).normal(size=(128, DIM)).astype(np.float32)
    faiss.normalize_L2(vectors)
    index = faiss.IndexIVFFlat(faiss.IndexFlatIP(DIM), DIM, 2, faiss.METRIC_INNER_PRODUCT)
    index.train(vectors)
    index.add(vectors)
    path = tmp_path / "segment.ivf"
    _write_ivf(path, index, faiss, np)
    for probes in (1, 2):
        index.nprobe = probes
        reader = MappedInvertedFile(path, len(vectors), probes, np)
        for query in (vectors[16:17], vectors[79:80]):
            scores, ids = reader.search(query, 12)
            expected, expected_ids = index.search(query, 12)
            assert np.array_equal(ids, expected_ids)
            assert np.allclose(scores, expected, atol=1e-6)


@pytest.mark.parametrize("sharded", [False, True])
def test_people_candidates_merge_delta_filter_visibility_and_restore(
    container, client, tmp_path, monkeypatch, sharded
):
    pytest.importorskip("faiss")
    monkeypatch.setattr("services.api.people.PEOPLE_PAGE", 2)
    if sharded:
        monkeypatch.setattr("pvi_core.people.ann.SHARD_ROWS", 2)
    with container.store.write() as tx:
        tx.connection.execute(
            text(
                "INSERT INTO libraries(library_id,root,root_key,display_name,enabled,revision,created_at) "
                "VALUES('test','root','root','test',1,1,'now')"
            )
        )
        _, face = seed_face(tx, 0, 1, 0)
        near_asset, near = seed_face(tx, 1, 1, 0.02)
        far_asset, far = seed_face(tx, 2, 0, 1)
    url = "/api/people/neighbors"
    assert client.get(url, params={"face": face}).status_code == 503
    generation = build_candidates(container.store, container.settings.data_dir)
    assert ("segments" in generation) == sharded
    page = client.get("/api/people").json()
    assert page["indexed_page"] and [row["id"] for row in page["faces"]] == [face, near]
    cursor = {"after": page["next_after"], "page_version": page["version"]}
    tail = client.get("/api/people", params=cursor).json()
    assert [row["id"] for row in tail["faces"]] == [far]
    assert tail["next_after"] is None

    def search():
        response = client.get(url, params={"face": face, "limit": 8})
        assert response.status_code == 200, response.text
        return response.json()

    initial = search()
    assert initial["radius_complete"]
    assert [row["face_id"] for row in initial["items"]] == [near]
    with container.store.write() as tx:
        tx.connection.execute(
            text("UPDATE asset_visibility SET hidden=1 WHERE asset_id=:a"), {"a": near_asset}
        )
        vector = array("f", [1, 0.06] + [0] * 766)
        tx.connection.execute(
            text("UPDATE people_faces SET feature=:v WHERE id=:f"), {"v": vector.tobytes(), "f": far}
        )
        _, added = seed_face(tx, 3, 1, 0.03)
    result = search()
    assert result["generation"] == generation["generation"] and result["delta"] == 2
    assert [row["face_id"] for row in result["items"]] == [added, far]
    assert result["local_tree"]["faces"] == [face, added, far]
    assert len(result["local_tree"]["merges"]) == 2
    assert client.get(url, params={"face": near}).status_code == 404
    changed_page = client.get("/api/people", params=cursor).json()
    assert changed_page["after"] == -1
    assert [row["id"] for row in changed_page["faces"]] == [face, far]

    service = maintenance()
    service.backup(container.store, container.settings.data_dir, tmp_path / "ann-backup")
    settings = container.settings.model_copy(update={"data_dir": tmp_path / "ann-restored"})
    service.restore(tmp_path / "ann-backup", settings.data_dir)
    restored = build(settings)
    try:
        with restored.store.read() as tx:
            assert PeopleCandidates(settings.data_dir).search(tx, face, 8) == result
    finally:
        restored.store.engine.dispose()

    with container.store.write() as tx:
        remove_observations(tx, {far_asset})
    assert [row["face_id"] for row in search()["items"]] == [added]
    generation = build_candidates(container.store, container.settings.data_dir)
    assert generation["count"] == 3
    assert search()["delta"] == 0
    assert [row["face_id"] for row in search()["items"]] == [added]

    def edit(action, **params):
        version = client.get("/api/people").json()["version"]
        return client.post(
            "/api/people/edit",
            headers={"Idempotency-Key": uuid4().hex},
            json={"version": version, "action": action, **params},
        )

    saved = edit("save-candidates", face=face, members=[face, added], name="局部组")
    assert saved.status_code == 200, saved.text
    group = saved.json()["group"]
    assert client.get("/api/people", params={"face": added}).json()["saved_group"]["key"] == group
    assert edit("save-candidates", face=added, members=[added], name="冲突组").status_code == 409
    assert edit("save-group", group=group, name="重命名").status_code == 200
    assert client.get("/api/people", params={"face": face}).json()["saved_group"]["name"] == "重命名"
    assert edit("undo").status_code == 200
    assert edit("undo").status_code == 200
    assert client.get("/api/people", params={"face": face}).json()["saved_group"] is None

    with container.store.write() as tx:
        tx.connection.execute(
            text("INSERT INTO people_face_changes(seq,face_id) VALUES(:seq,:face)"),
            {"seq": generation["watermark"] + 4097, "face": face},
        )
    response = client.get(url, params={"face": face})
    assert response.status_code == 409
    assert "PEOPLE_ANN_REBUILD_REQUIRED" in response.text
