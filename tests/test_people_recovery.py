"""Exercise the scan owner, catalogue, and publication without downloading model weights."""

import base64
import hashlib
import io
import json
from threading import Event
from uuid import uuid4

import numpy as np
import pytest
from PIL import Image
from scipy.cluster.hierarchy import fcluster, linkage
from scipy.spatial.distance import squareform
from sklearn.cluster import HDBSCAN
from sklearn.metrics import adjusted_rand_score

from pvi_core.people import bounded_cluster as graph
from pvi_core.people import infer, receipts
from pvi_core.people.ann import active_pointer
from pvi_core.people.catalog import Catalog
from pvi_core.people.distances import validate_distance_backup
from services.worker import people_scan
from services.worker.main import run_worker


def inputs(n):
    rng = np.random.default_rng(227)
    return (rng.normal(size=(7, 768))[np.arange(n) % 7] + rng.normal(size=(n, 768)) * 0.27).astype("<f4")


def test_cluster_matches_exact_and_incremental():
    features = inputs(115)
    u = features / np.linalg.norm(features, axis=1, keepdims=True)
    d = graph.distances(u, u)
    d = (d + d.T) / 2
    np.fill_diagonal(d, 0)
    oracle = linkage(squareform(d), method="complete")
    expected = HDBSCAN(metric="precomputed", min_cluster_size=3, min_samples=2).fit_predict(d.astype(float))
    old = graph.build(features[:91])
    for previous in (None, (91, old[2], old[3])):
        tree, density, _, _ = graph.build(features, previous=previous)
        assert adjusted_rand_score(expected, density) == 1
        for cut in (graph.RADIUS * 0.85 / 1.15, graph.RADIUS / 1.15, graph.RADIUS):
            groups = {i: [i] for i in range(len(u))}
            for i, (a, b, height, _) in enumerate(tree, len(u)):
                if height > cut:
                    break
                groups[i] = groups.pop(a) + groups.pop(b)
            labels = np.empty(len(u), dtype=int)
            for i, members in groups.items():
                labels[members] = i
            assert adjusted_rand_score(fcluster(oracle, cut, criterion="distance"), labels) == 1
    with pytest.raises(InterruptedError):
        graph.build(features, stop=lambda: True)


def seed(c, root, count, offset=0):
    ids = []
    with c.store.write() as tx:
        library = c.assets.register(tx, str(root), "test") if not offset else c.assets.libraries(tx)[0]
    for i, vec in enumerate(inputs(count), offset):
        path = root / f"{i}.png"
        image = Image.new("RGB", (32, 40), (i, 0, 47))
        image.save(path)
        info = c.assets.inspect(path, root)
        with c.store.write() as tx:
            aid = c.assets.record(tx, library["library_id"], path, info, "test")
        ids.append(aid)
        stream = io.BytesIO()
        image.save(stream, "JPEG")
        vectors = vec.tobytes() if i else b""
        record = dict(
            digest=info.sha256,
            vectors=base64.b64encode(vectors).decode(),
            vector_hash=hashlib.sha256(vectors).hexdigest(),
            faces=[dict(id=aid + "-1", asset=aid, box=[0, 0, 32, 40])] if i else [],
        )
        receipts.save(
            c.settings.data_dir,
            receipts.recipe(infer.WEIGHTS),
            aid,
            record,
            [stream.getvalue()] if i else [],
            image.size,
        )
    return ids


def test_recovery_atomic_publication_and_edits(container, client, tmp_path, monkeypatch):
    c = container
    root = tmp_path / "originals"
    root.mkdir()
    ids = seed(c, root, 9)
    monkeypatch.setattr(people_scan, "GRAPH_THRESHOLD", 1)
    monkeypatch.setattr(people_scan, "runtime", lambda: {})
    monkeypatch.setattr(infer, "DetectionModels", lambda *_: pytest.fail("repeated inference"))
    stages = []

    def model(c, config, folder, phase, jid, token, counts, stopping):
        stages.append(phase)
        if phase == "detect":
            infer.detect_faces(folder)
        else:
            graph.cluster(folder)
        return 0

    monkeypatch.setattr(people_scan, "run_model", model)

    def scan():
        with c.store.write() as tx:
            jid = c.jobs.submit_people(tx, {"assets": ids})["job_id"]
        run_worker(c, once=True)
        with c.store.read() as tx:
            return c.jobs.get(tx, jid)

    first = scan()
    assert first["state"] == "SUCCEEDED", first
    assert first["checkpoint"]["resumed_detected"] == 9

    def edit(action, **params):
        view = client.get("/api/people?mode=step-0").json()
        response = client.post(
            "/api/people/edit",
            json=dict(action=action, version=view["version"], mode="step-0", **params),
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 200, response.text

    edit("assign", face=ids[1] + "-1", name="kept")
    groups = client.get("/api/people?mode=step-0").json()["groups"]
    target = next(g["key"] for g in groups if g["saved"])
    candidate = next(g["key"] for g in groups if ids[2] + "-1" in g["items"])
    edit("merge-group", group=candidate, target_group=target)
    assert len(client.get("/api/people").json()["groups"][0]["items"]) == 2
    edit("assign", face=ids[2] + "-1", name="split")
    edit("skip", face=ids[3] + "-1")
    with c.store.read() as tx:
        pointer = active_pointer(tx)
        state = Catalog(tx).state
        assert {g["name"]: g["items"] for g in state["groups"].values()} == {
            "kept": [ids[1] + "-1"],
            "split": [ids[2] + "-1"],
        }
        assert state["skipped"] == [ids[3] + "-1"]
    ids.extend(seed(c, root, 3, 10))
    monkeypatch.setattr(people_scan, "MAX_DELTA", 1)
    with monkeypatch.context() as patch:

        def fail(*args, **kwargs):
            assert client.get("/api/people").status_code == 200
            raise OSError("injected index failure")

        patch.setattr(people_scan, "stage_candidates", fail)
        assert scan()["state"] == "FAILED"
    with c.store.read() as tx:
        assert active_pointer(tx) == pointer
        assert len(Catalog(tx).ids) == 8
    second = scan()
    assert second["state"] == "SUCCEEDED", second
    assert second["checkpoint"]["resumed_detected"] == 3
    assert second["checkpoint"]["reused_graph"]
    with c.store.read() as tx:
        assert active_pointer(tx)["generation"] != pointer["generation"]
        assert Catalog(tx).state == state
        assert len(Catalog(tx).ids) == 11
    assert client.get("/api/people", params={"mode": "hdb"}).status_code == 200
    validate_distance_backup(c.store.path)
    assert stages == ["detect", "bounded"] * 3


def test_existing_matrix_migrates_and_retirement_keeps_ordinals(container, tmp_path, monkeypatch):
    from pvi_core.people.retirement import remove_observations

    c = container
    root = tmp_path / "existing"
    root.mkdir()
    ids = seed(c, root, 7)
    monkeypatch.setattr(people_scan, "runtime", lambda: {})
    monkeypatch.setattr(people_scan, "GRAPH_THRESHOLD", 3)

    def run(c, config, folder, phase, jid, token, counts, stopping):
        if phase == "detect":
            infer.detect_faces(folder)
        elif phase == "cluster":
            assert (folder / "new.vec").stat().st_size == 3072
            infer.write_distance_rows(folder, np.zeros((1, 1), dtype="<f4"), 0)
            (folder / "result.json").write_text(json.dumps({"tree": [], "density": [-1]}))
        else:
            graph.cluster(folder)
        return 0

    monkeypatch.setattr(people_scan, "run_model", run)
    for batch in [ids[:2], ids[:6], ids[:2] + ids[3:]]:
        with c.store.write() as tx:
            jid = c.jobs.submit_people(tx, {"assets": batch})["job_id"]
        run_worker(c, once=True)
        with c.store.read() as tx:
            job = c.jobs.get(tx, jid)
            assert job["state"] == "SUCCEEDED", job
            catalogue = Catalog(tx)
            assert bool(catalogue.graph) == (len(batch) > 2)
            assert tx.connection.exec_driver_sql("SELECT count(*) FROM people_distance_rows").scalar() == 1
            assert catalogue.ids == [i + "-1" for i in batch[1:]]
        if ids[2] in batch:
            with c.store.write() as tx:
                remove_observations(tx, {ids[2]})
        validate_distance_backup(c.store.path)


def test_recovery_budget_and_lease_diagnostics(container):
    c = container
    with c.store.write() as tx:
        jid = c.jobs.submit_people(tx, {"assets": [str(uuid4())]})["job_id"]
    for i in range(c.jobs.max_attempts):
        job = c.jobs.claim("test")
        assert job["job_id"] == jid
        with c.store.write() as tx:
            tx.connection.exec_driver_sql("UPDATE jobs SET lease_until=0 WHERE job_id=?", (jid,))
            c.jobs.recover_claims(tx)
    with c.store.read() as tx:
        result = c.jobs.get(tx, jid)
        assert result["state"] == "FAILED" and result["error"]["code"] == "LEASE_EXPIRED"


def test_only_new_durable_progress_resets_retries(container):
    c = container
    with c.store.write() as tx:
        jid = c.jobs.submit_people(tx, {"assets": [str(uuid4()) for _ in range(12)]})["job_id"]
    for high in range(c.jobs.max_attempts + 2):
        job = c.jobs.claim("successor")
        assert job["job_id"] == jid
        with c.store.write() as tx:
            token = job["lease_token"]
            for completed in (0, high, high + 1):
                c.jobs.checkpoint(tx, jid, token, {"previous_scanned": high, "scanned": completed})
                attempts = tx.connection.exec_driver_sql(
                    "SELECT attempts FROM jobs WHERE job_id=?", (jid,)
                ).scalar()
                assert attempts == (2 if high and completed <= high else 1)
        c.store.begin_epoch()


def test_invalid_receipt_and_conflicting_worker(tmp_path):
    aid, digest = str(uuid4()), "a" * 64
    zero = dict(digest=digest, faces=[], vectors="", vector_hash=hashlib.sha256(b"").hexdigest())
    path = receipts.location(tmp_path, "v1", aid, digest)
    receipts.save(tmp_path, "v1", aid, zero, [], (10, 10))
    original = path.read_bytes()
    receipts.save(tmp_path, "v1", aid, dict(zero, stale=True), [], (10, 10))
    assert path.read_bytes() == original
    assert receipts.restore(tmp_path, "v2", aid, digest, (10, 10), tmp_path) is None
    path.write_bytes(original[:-1])
    assert receipts.restore(tmp_path, "v1", aid, digest, (10, 10), tmp_path) is None
    receipts.save(tmp_path, "v1", aid, zero, [], (10, 10))
    assert receipts.restore(tmp_path, "v1", aid, digest, (10, 10), tmp_path) == ([], b"")


def test_dense_graph_fails_closed(monkeypatch):
    monkeypatch.setattr(graph, "MAX_EDGES", 4)
    with pytest.raises(MemoryError):
        graph.build(np.ones((8, 768), dtype=np.float32))


def test_busy_progress_marker_is_retried(tmp_path, monkeypatch):
    marker = tmp_path / "progress-1"
    marker.write_text("3 1")
    with monkeypatch.context() as patch:

        def busy(path):
            raise PermissionError

        patch.setattr(type(marker), "read_text", busy)
        assert people_scan.latest_progress(tmp_path, 0) == (0, ())
    assert people_scan.latest_progress(tmp_path, 0) == (1, ["3", "1"])


def test_graph_preflight_preserves_reserves():
    from pvi_core.people.capacity import GIB, check_graph_index

    check_graph_index(28_123, 12 * GIB, 16 * GIB)
    for count, ram, disk in [(28_123, 6, 16), (28_123, 16, 8), (100_001, 16, 16)]:
        with pytest.raises(people_scan.PVIError, match="有界聚类"):
            check_graph_index(count, ram * GIB, disk * GIB)


def test_epoch_takeover_and_independent_scratch(container):
    c = container
    with c.store.write() as tx:
        jid = c.jobs.submit_people(tx, {"assets": [str(uuid4())]})["job_id"]
    old = c.jobs.claim("old")
    with people_scan.workspace(c, jid, Event()) as first:
        c.store.begin_epoch()
        successor = c.jobs.claim("new")
        assert successor["checkpoint"]["last_interruption"] == "SERVICE_RESTART"
        with people_scan.workspace(c, jid, Event()) as second:
            assert second != first
            (second / "owner").write_bytes(b"current")
            with c.store.write() as tx, pytest.raises(people_scan.PVIError) as error:
                c.jobs.checkpoint(tx, jid, old["lease_token"], {})
            assert error.value.code == "LEASE_LOST"
            people_scan.clean_terminal_workspaces(c)
            assert (second / "owner").read_bytes() == b"current"


def test_reused_zero_and_portraits_survive_lifecycle(container, tmp_path, monkeypatch):
    c = container
    root = tmp_path / "sources"
    root.mkdir()
    ids = seed(c, root, 4)
    monkeypatch.setattr(people_scan, "runtime", lambda: {})
    monkeypatch.setattr(infer, "DetectionModels", lambda *_: pytest.fail("repeated model execution"))
    monkeypatch.setattr(people_scan, "GRAPH_THRESHOLD", 1)
    actions = iter(["pause", "cancel", "error", "success"])

    def run(c, config, folder, phase, jid, token, counts, stopping):
        if phase == "bounded":
            graph.cluster(folder)
            return 0
        action = next(actions)
        infer.detect_faces(folder)
        assert json.loads((folder / "detect-stats.json").read_text())["resumed_detected"] == 4
        if action == "pause":
            stopping.stopping.set()
        elif action == "cancel":
            with c.store.write() as tx:
                c.jobs.cancel(tx, jid)
        elif action == "error":
            return 7
        return 0

    from services.worker.main import execute_job

    monkeypatch.setattr(people_scan, "run_model", run)
    for expected in ["QUEUED", "CANCELLED", "FAILED", "SUCCEEDED"]:
        with c.store.write() as tx:
            jid = c.jobs.submit_people(tx, {"assets": ids})["job_id"]
        execute_job(c, c.jobs.claim("test"), Event())
        with c.store.read() as tx:
            job = c.jobs.get(tx, jid)
            assert job["state"] == expected, job
            if expected == "QUEUED":
                assert job["checkpoint"]["last_interruption"] == "SERVICE_STOP"
            if expected == "CANCELLED":
                assert job["checkpoint"]["last_interruption"] == "TASK_CANCELLED"
            if expected == "FAILED":
                assert job["error"]["code"] == "PEOPLE_PROCESS_EXITED"
                assert job["error"]["exit_code"] == 7
            assert tx.connection.exec_driver_sql("SELECT count(*) FROM people_scans").scalar_one() == (
                4 if expected == "SUCCEEDED" else 0
            )
        people_scan.clean_terminal_workspaces(c)
        assert len(list((c.settings.data_dir / "people-receipts").glob("*/*.json"))) == 4
