import threading
from uuid import uuid4

from fastapi.testclient import TestClient
from test_annotations_api import P, grade, post, prepared
from test_visual_search import TestEncoder, add, configured

from pvi_core.bootstrap.container import build, maintenance
from services.api.app import create_app
from services.worker.main import run_worker


def group_ready(c, api, pid):
    base = P + "/" + pid
    groups = api.get(base + "/clusters?limit=200").json()
    for pair in api.get(base + "/cluster-candidates?limit=200").json()["items"]:
        post(
            api,
            base + f"/cluster-candidates/{pair['pair_id']}/review",
            {"expected_pair_revision": pair["revision"], "decision": "DIFFERENT"},
        )
    for group in groups["items"]:
        for a in group["members"]:
            post(
                api,
                base + f"/assets/{a['asset_id']}/review",
                {"expected_review_revision": a["review_revision"], "reviewed": True},
            )
    groups = api.get(base + "/clusters").json()
    return post(api, base + "/clusters/confirm", {"expected_cluster_revision": groups["cluster_revision"]})


def freeze(api, pid):
    base = P + "/" + pid
    p = api.get(base).json()
    g = api.get(base + "/clusters").json()
    return post(
        api,
        base + "/snapshots",
        {
            "expected_annotation_revision": p["annotation_revision"],
            "expected_cluster_revision": g["cluster_revision"],
        },
        status=201,
    )


def activate(api, pid):
    p = api.get(P + "/" + pid).json()
    return post(
        api,
        P + f"/{pid}/activate",
        {
            "expected_revision": p["revision"],
            **{k: p[k] for k in ("pool_hash", "query_set_hash", "protocol_version")},
        },
    )


def test_cluster_conflict_partition_history_and_revision(tmp_path):
    c = configured(tmp_path)
    a, _ = add(c, tmp_path / "red", "red")
    b, _ = add(c, tmp_path / "blue", "blue")
    with TestClient(create_app(c, "test")) as api:
        api.headers["Authorization"] = "Bearer test"
        pid = post(
            api,
            P,
            {"name": "分组", "source": {"library_ids": [a["library_id"], b["library_id"]], "count": 2}},
            status=202,
        )["project_id"]
        run_worker(c, once=True)
        base = P + "/" + pid
        groups = api.get(base + "/clusters").json()
        old_version = groups["cluster_version"]
        pair = api.get(base + "/cluster-candidates").json()["items"][0]
        post(
            api,
            base + f"/cluster-candidates/{pair['pair_id']}/review",
            {"expected_pair_revision": 0, "decision": "DIFFERENT"},
        )
        groups = api.get(base + "/clusters").json()
        merge = {
            "expected_cluster_revision": groups["cluster_revision"],
            "operation": "MERGE",
            "group_ids": [g["group_id"] for g in groups["items"]],
        }
        post(api, base + "/clusters/revise", merge, status=409)
        post(
            api,
            base + f"/cluster-candidates/{pair['pair_id']}/review",
            {"expected_pair_revision": 1, "decision": "SAME"},
        )
        merge["expected_cluster_revision"] = api.get(base + "/clusters").json()["cluster_revision"]
        merged = post(api, base + "/clusters/revise", merge)
        assert len(merged["items"]) == 1 and merged["cluster_version"] != old_version
        post(api, base + "/clusters/revise", merge, status=409)
        members = merged["items"][0]["members"]
        split = post(
            api,
            base + "/clusters/revise",
            {
                "expected_cluster_revision": merged["cluster_revision"],
                "operation": "SPLIT",
                "group_id": merged["items"][0]["group_id"],
                "partitions": [[members[0]["asset_id"]], [members[1]["asset_id"]]],
            },
        )
        assert split["stats"]["conflicts"] == 1
        post(
            api,
            base + "/clusters/confirm",
            {"expected_cluster_revision": split["cluster_revision"]},
            status=409,
        )
        group_ready(c, api, pid)
        history = api.get(base + "/clusters/history").json()["items"]
        assert len(next(v for v in history if v["cluster_version"] == old_version)["groups"]) == 2
        with c.store.read() as tx:
            assert len(c.evaluation.repo.rows(tx, "cluster_members", cluster_version=old_version)) == 2
    c.store.engine.dispose()


def test_snapshot_fixed_rankings_reports_and_staleness(tmp_path, monkeypatch):
    c = configured(tmp_path)
    red, j1 = add(c, tmp_path / "red", "red")
    blue, j2 = add(c, tmp_path / "blue", "blue")
    active = j1["checkpoint"]["generation_id"]
    candidate = j2["checkpoint"]["generation_id"]
    c.search.activate(active, 0)
    with c.store.read() as tx:
        red_id = c.assets.list_assets(tx, [red["library_id"]], False, "imported_asc", None, 50)["items"][0][
            "asset_id"
        ]
    with TestClient(create_app(c, "test")) as api:
        api.headers["Authorization"] = "Bearer test"
        pid = post(
            api,
            P,
            {"name": "报告", "source": {"library_ids": [red["library_id"], blue["library_id"]], "count": 2}},
            status=202,
        )["project_id"]
        run_worker(c, once=True)
        base = P + "/" + pid
        q = post(
            api,
            base + "/queries",
            {"text": "red", "language": "en", "category": "COLOR", "intent_id": "red"},
            status=201,
        )
        post(
            api,
            base + f"/queries/{q['query_version']}/review",
            {"expected_query_revision": 1, "decision": "ACCEPT"},
        )
        decisions = []
        for item in api.get(base + "/items").json()["items"]:
            decisions.append(
                post(
                    api,
                    base + f"/items/{item['item_id']}/judgments",
                    grade(0, 2 if item["asset_id"] == red_id else 0),
                    status=201,
                )
            )
        activate(api, pid)
        group_ready(c, api, pid)
        snapshot = freeze(api, pid)
        run = post(
            api,
            base + "/ranking-runs",
            {"snapshot_id": snapshot["snapshot_id"], "candidate_ids": [candidate]},
            status=202,
        )
        run_worker(c, once=True)
        assert api.get(base + f"/ranking-runs/{run['run_id']}").json()["state"] == "SUCCEEDED"
        assert c.search.status()["generation_id"] == active and c.search.status()["index_revision"] == 1
        report = post(
            api,
            base + "/reports",
            {"snapshot_id": snapshot["snapshot_id"], "registered_candidate_ids": [candidate]},
            status=202,
        )
        run_worker(c, once=True)
        result = api.get(base + f"/reports/{report['report_id']}").json()
        assert result["state"] == "SUCCEEDED" and result["validity"] == "CURRENT"
        assert result["result"]["models"][candidate]["overall"]["macro"]["ndcg"] == 1
        assert result["release_gate"] == "NOT_RUN"
        original = result["result"]

        from sqlalchemy import text

        with c.store.write() as tx:
            candidate_input = c.evaluation.task_object(tx, pid, "workflows.annotation.rank", run["run_id"])[
                "candidates_json"
            ]
            tx.connection.execute(
                text("UPDATE annotation_ranking_runs SET candidates_json='broken' WHERE run_id=:r"),
                {"r": run["run_id"]},
            )
        assert api.get(base).status_code == 200
        assert api.get(base + "/ranking-runs").json()["items"][0]["validity"] == "INVALID"
        assert api.get(base + "/reports").json()["items"][0]["validity"] == "INVALID"
        with c.store.write() as tx:
            tx.connection.execute(
                text("UPDATE annotation_ranking_runs SET candidates_json=:j WHERE run_id=:r"),
                {"j": candidate_input, "r": run["run_id"]},
            )

        from sqlalchemy import text

        with c.store.write() as tx:
            stored = c.evaluation.task_object(tx, pid, "evaluation.annotation.report", report["report_id"])
            tx.connection.execute(
                text("UPDATE evaluation_reports SET result_json='{}' WHERE report_id=:r"),
                {"r": report["report_id"]},
            )
        assert api.get(base + f"/reports/{report['report_id']}").status_code == 409
        assert api.get(base + "/reports").json()["items"][0]["validity"] == "INVALID"
        assert api.get(base).status_code == 200
        with c.store.write() as tx:
            tx.connection.execute(
                text("UPDATE evaluation_reports SET result_json=:j WHERE report_id=:r"),
                {"j": stored["result_json"], "r": report["report_id"]},
            )
            snapshot_raw = c.evaluation.snapshot_data(tx, pid, snapshot["snapshot_id"])[0]["data_json"]
            tx.connection.execute(
                text("UPDATE annotation_snapshots SET data_json='{}' WHERE snapshot_id=:s"),
                {"s": snapshot["snapshot_id"]},
            )
        assert api.get(base).status_code == 200
        assert api.get(base + "/snapshots").json()["items"][0]["validity"] == "INVALID"
        with c.store.write() as tx:
            tx.connection.execute(
                text("UPDATE annotation_snapshots SET data_json=:j WHERE snapshot_id=:s"),
                {"j": snapshot_raw, "s": snapshot["snapshot_id"]},
            )
        incomplete = post(
            api,
            base + "/ranking-runs",
            {"snapshot_id": snapshot["snapshot_id"], "candidate_ids": [active]},
            status=202,
        )
        run_worker(c, once=True)
        failed = api.get(base + f"/ranking-runs/{incomplete['run_id']}").json()
        assert (
            failed["state"] == "FAILED"
            and failed["error"]["code"] == "INDEX_POOL_MISMATCH"
            and failed["checksum"] is None
        )
        cancelled = post(
            api,
            base + "/ranking-runs",
            {"snapshot_id": snapshot["snapshot_id"], "candidate_ids": [candidate]},
            status=202,
        )
        stopping = threading.Event()
        rank = c.search.rank_fixed

        def cancel_after_query(*args):
            value = rank(*args)
            stopping.set()
            return value

        monkeypatch.setattr(c.search, "rank_fixed", cancel_after_query)
        run_worker(c, stopping=stopping, once=True)
        aborted = api.get(base + f"/ranking-runs/{cancelled['run_id']}").json()
        assert aborted["state"] == "CANCELLED" and aborted["checksum"] is None
        monkeypatch.setattr(c.search, "rank_fixed", rank)
        post(api, f"/api/jobs/{aborted['job_id']}/retry", {}, status=202)
        run_worker(c, once=True)
        resumed = api.get(base + f"/ranking-runs/{cancelled['run_id']}").json()
        assert (
            resumed["state"] == "SUCCEEDED"
            and resumed["checksum"] == api.get(base + f"/ranking-runs/{run['run_id']}").json()["checksum"]
        )
        maintenance().backup(c.store, c.settings.data_dir, tmp_path / "b-backup")
        maintenance().restore(tmp_path / "b-backup", tmp_path / "b-restored")
        restored = build(
            c.settings.model_copy(update={"data_dir": tmp_path / "b-restored"}), encoder_factory=TestEncoder
        )
        with restored.store.read() as tx:
            assert restored.evaluation.report(tx, pid, report["report_id"])["result"] == original
            assert restored.evaluation.grouping(tx, pid)["confirmed"]
        restored.store.engine.dispose()
        corrected = decisions[0]
        post(api, base + f"/events/{corrected['event_id']}/correct", grade(1, 1))
        stale = api.get(base + f"/reports/{report['report_id']}").json()
        assert stale["validity"] == "STALE" and stale["result"] == original
        post(
            api,
            base + "/reports",
            {"snapshot_id": snapshot["snapshot_id"], "registered_candidate_ids": [candidate]},
            status=409,
        )
    c.store.engine.dispose()


def test_freeze_requires_full_labels_semantic_resolution_and_verified_assets(container, client, source):
    pid, q, item, _ = prepared(container, client, source)
    base = P + "/" + pid
    activate(client, pid)
    group_ready(container, client, pid)
    p = client.get(base).json()
    g = client.get(base + "/clusters").json()
    post(
        client,
        base + "/snapshots",
        {
            "expected_annotation_revision": p["annotation_revision"],
            "expected_cluster_revision": g["cluster_revision"],
        },
        status=409,
    )
    post(client, base + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    issue = post(
        client,
        base + "/issues",
        {
            "issue_id": str(uuid4()),
            "type": "QUERY_AMBIGUOUS",
            "description": "需要明确语义",
            "query_version": q["query_version"],
        },
        status=201,
    )["issue"]
    post(
        client,
        base + f"/issues/{issue['issue_id']}/review",
        {"expected_issue_revision": 1, "action": "RESOLVE", "resolution": "旧版只保存了文字"},
    )
    p = client.get(base).json()
    post(
        client,
        base + "/snapshots",
        {
            "expected_annotation_revision": p["annotation_revision"],
            "expected_cluster_revision": g["cluster_revision"],
        },
        status=409,
    )
    post(
        client,
        base + f"/issues/{issue['issue_id']}/review",
        {
            "expected_issue_revision": 2,
            "action": "RESOLVE",
            "resolution": "确认原语义",
            "query_resolution": "CONFIRM_ORIGINAL",
        },
    )
    snap = freeze(client, pid)
    assert snap["asset_count"] == 1 and snap["validity"] == "CURRENT"
    (source / "blue.png").unlink()
    p = client.get(base).json()
    post(
        client,
        base + "/snapshots",
        {
            "expected_annotation_revision": p["annotation_revision"],
            "expected_cluster_revision": g["cluster_revision"],
        },
        status=409,
    )
    assert client.get(base + f"/snapshots/{snap['snapshot_id']}").json()["validity"] == "STALE"


def test_invalid_partition_and_unsure_never_confirm(container, client, source):
    pid, _, _, _ = prepared(container, client, source)
    base = P + "/" + pid
    g = client.get(base + "/clusters").json()
    member = g["items"][0]["members"][0]
    post(
        client,
        base + "/clusters/revise",
        {
            "expected_cluster_revision": g["cluster_revision"],
            "operation": "SPLIT",
            "group_id": g["items"][0]["group_id"],
            "partitions": [[member["asset_id"]], [member["asset_id"]]],
        },
        status=409,
    )
    post(client, base + "/clusters/confirm", {"expected_cluster_revision": g["cluster_revision"]}, status=409)
    assert client.get(base + "/clusters").json()["cluster_revision"] == g["cluster_revision"]


def test_missing_preview_cannot_mark_asset_reviewed(container, client, source):
    pid, _, item, _ = prepared(container, client, source)
    with container.store.read() as tx:
        ref = container.assets.detail(tx, item["asset_id"])["thumbnail_ref"]
    (container.settings.data_dir / "thumbnails" / ref).unlink()
    post(
        client,
        P + f"/{pid}/assets/{item['asset_id']}/review",
        {"expected_review_revision": 0, "reviewed": True},
        status=409,
    )
    assert client.get(P + f"/{pid}/clusters").json()["stats"]["assets_reviewed"] == 0


def test_label_change_during_freeze_rejects_snapshot(container, client, source, monkeypatch):
    pid, _, item, _ = prepared(container, client, source)
    base = P + "/" + pid
    saved = post(client, base + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    activate(client, pid)
    group_ready(container, client, pid)
    p = client.get(base).json()
    g = client.get(base + "/clusters").json()
    original = container.evaluation.verify_pool

    def concurrent_edit(*args, **kwargs):
        proof = original(*args, **kwargs)
        preview = container.assets.verify_annotation_preview(item["asset_id"], "THUMBNAIL")
        with container.store.write() as tx:
            container.annotations.judge(
                tx,
                pid,
                item["item_id"],
                {**grade(1, 1), "_verified_preview": preview},
                "CORRECT",
                saved["event_id"],
            )
        return proof

    monkeypatch.setattr(container.evaluation, "verify_pool", concurrent_edit)
    post(
        client,
        base + "/snapshots",
        {
            "expected_annotation_revision": p["annotation_revision"],
            "expected_cluster_revision": g["cluster_revision"],
        },
        status=409,
    )
    assert client.get(base + "/snapshots").json()["items"] == []


def test_upgrade_a_project_preserves_labels_and_legacy_issue(tmp_path):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    from pvi_core.platform.adapters.database import Database
    from pvi_core.platform.config import Settings

    data = tmp_path / "legacy"
    store = Database(data)
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    pid, aid, qid, iid, eid, issue = [str(uuid4()) for _ in range(6)]
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0003_annotations")
        conn.execute(text("INSERT INTO app_state VALUES('local_user_id','fixture')"))
        conn.execute(
            text(
                "INSERT INTO assets(asset_id,sha256,format,width,height,created_at) VALUES(:a,:s,'PNG',1,1,'2026-10-22')"
            ),
            {"a": aid, "s": "a" * 64},
        )
        conn.execute(
            text(
                "INSERT INTO annotation_projects(project_id,name,purpose,state,source_json,source_catalog_revision,pool_hash,protocol_version,query_set_hash,created_at,updated_at) VALUES(:p,'legacy','DEVELOPMENT','DRAFT','{}',0,'hash','full-pool-0-1-2-v1','query','2026-10-22','2026-10-22')"
            ),
            {"p": pid},
        )
        conn.execute(
            text(
                "INSERT INTO annotation_project_assets(project_id,asset_id,asset_sha256,ordinal) VALUES(:p,:a,:s,0)"
            ),
            {"p": pid, "a": aid, "s": "a" * 64},
        )
        conn.execute(
            text(
                "INSERT INTO annotation_queries(query_version,logical_query_id,project_id,intent_id,language,category,text,review_status,ordinal) VALUES(:q,:q,:p,'i','zh','OTHER','旧查询','ACCEPTED',0)"
            ),
            {"q": qid, "p": pid},
        )
        conn.execute(
            text(
                "INSERT INTO annotation_items(item_id,project_id,query_version,asset_id,ordinal) VALUES(:i,:p,:q,:a,0)"
            ),
            {"i": iid, "p": pid, "q": qid, "a": aid},
        )
        conn.execute(
            text("INSERT INTO audit_events VALUES(1,'annotation.judgment',:i,'fixture','{}','2026-10-22')"),
            {"i": iid},
        )
        conn.execute(
            text(
                "INSERT INTO annotation_events(event_id,item_id,event_seq,local_user_id,kind,decision,grade,preview_kind,created_at) VALUES(:e,:i,1,'fixture','GRADE','GRADE',2,'THUMBNAIL','2026-10-22')"
            ),
            {"e": eid, "i": iid},
        )
        conn.execute(
            text("UPDATE annotation_items SET current_effective_event_id=:e,last_event_id=:e,revision=1"),
            {"e": eid},
        )
        conn.execute(
            text(
                "INSERT INTO annotation_issues(issue_id,project_id,query_version,type,description,state,resolution,created_at) VALUES(:i,:p,:q,'QUERY_AMBIGUOUS','旧疑问','RESOLVED','旧文字','2026-10-22')"
            ),
            {"i": issue, "p": pid, "q": qid},
        )
    store.engine.dispose()
    c = build(Settings(data_dir=data), initialize=True)
    with c.store.read() as tx:
        g = c.evaluation.grouping(tx, pid)
        assert len(g["items"]) == 1 and g["stats"]["assets_reviewed"] == 0 and not g["candidate_ready"]
        assert c.annotations.item(tx, pid, iid)["grade"] == 2
        assert c.annotations.issues(tx, pid)[0]["query_resolution"] is None
        assert c.evaluation.blockers(tx, pid) == [issue]
        assert c.annotations.history(tx, pid, iid)[0]["event_seq"] == 1
    c.store.engine.dispose()


def test_process_exit_during_rank_publication_rolls_back_and_resumes(tmp_path):
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path

    from PIL import Image
    from sqlalchemy import text

    c = configured(tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    Image.new("RGB", (32, 32), "blue").save(source / "blue.png")
    with TestClient(create_app(c, "test")) as api:
        api.headers["Authorization"] = "Bearer test"
        pid, _, item, _ = prepared(c, api, source)
        base = P + "/" + pid
        post(api, base + f"/items/{item['item_id']}/judgments", grade(0), status=201)
        activate(api, pid)
        group_ready(c, api, pid)
        snapshot = freeze(api, pid)
        cid = api.get("/api/evaluation/retrieval-candidates").json()["items"][0]["candidate_id"]
        run = post(
            api,
            base + "/ranking-runs",
            {"snapshot_id": snapshot["snapshot_id"], "candidate_ids": [cid]},
            status=202,
        )
        code = """
import os,sys
from pathlib import Path
from test_visual_search import configured
from services.worker.main import run_worker
c=configured(Path(sys.argv[1]))
original=c.evaluation.publish_result
def crash(*args,**kwargs):
    original(*args,**kwargs)
    os._exit(27)
c.evaluation.publish_result=crash
run_worker(c,once=True)
"""
        proc = subprocess.run(
            [sys.executable, "-c", code, str(tmp_path)],
            env=dict(os.environ, PYTHONPATH=str(Path(__file__).parent)),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=30,
        )
        assert proc.returncode == 27
        interrupted = api.get(base + f"/ranking-runs/{run['run_id']}").json()
        assert interrupted["checksum"] is None
        with c.store.write() as tx:
            tx.connection.execute(
                text("UPDATE jobs SET lease_until=:t WHERE job_id=:j"),
                {"t": time.time() - 1, "j": run["job_id"]},
            )
        run_worker(c, once=True)
        resumed = api.get(base + f"/ranking-runs/{run['run_id']}").json()
        assert resumed["state"] == "SUCCEEDED" and resumed["checksum"]
        assert api.get(base + "/snapshots").json()["items"][0]["checksum"] == snapshot["checksum"]
        assert c.search.status()["generation_id"] is None
    c.store.engine.dispose()


def test_compute_disabled_preserves_annotation_grouping_and_snapshots(container, client, source):
    pid, _, item, _ = prepared(container, client, source)
    base = P + "/" + pid
    container.evaluation.compute = False
    post(client, base + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    activate(client, pid)
    group_ready(container, client, pid)
    snap = freeze(client, pid)
    assert snap["validity"] == "CURRENT"
    post(
        client,
        base + "/ranking-runs",
        {"snapshot_id": snap["snapshot_id"], "candidate_ids": ["not-needed"]},
        status=503,
    )
    post(
        client,
        base + "/reports",
        {"snapshot_id": snap["snapshot_id"], "registered_candidate_ids": ["not-needed"]},
        status=503,
    )
    assert client.get(base + "/clusters").json()["compute_available"] is False
    assert client.get(base).json()["progress"]["graded"] == 1
