def test_system_logs_exposes_job_failures_and_filters(container, client, source):
    with container.store.write() as tx:
        library = container.assets.register(tx, str(source), "System logs fixture")
        job = container.workflows.queue(tx, library["library_id"], catalog_only=True)
        container.store.audit(tx, "people.edit", "person", {"private_note": "redact this"})
    claimed = container.jobs.claim("test")
    identity, lease = job["job_id"], claimed["lease_token"]
    with container.store.write() as tx:
        container.jobs.item(tx, identity, lease, "hidden/path.png", "FAILED", "PIXEL_LIMIT_EXCEEDED")
        container.jobs.finish(tx, identity, lease, "PARTIAL")

    result = client.get("/api/system/logs?module=library&level=WARNING")
    assert result.status_code == 200
    rows = result.json()["items"]
    assert len(rows) == 1 and rows[0]["level"] == "WARNING"
    assert rows[0]["errors"][0]["code"] == "PIXEL_LIMIT_EXCEEDED"
    assert "hidden/path.png" not in result.text
    formats = client.get(f"/api/system/logs/jobs/{identity}/formats").json()
    assert formats["skipped"] == {} and "webp" in formats["supported"]
    ordinary = client.get("/api/system/logs?module=people&level=INFO")
    assert ordinary.json()["items"][0]["action"] == "people.edit"
    assert "redact this" not in ordinary.text
    first = client.get("/api/system/logs?limit=1").json()
    second = client.get("/api/system/logs", params={"limit": 1, "before": first["next"]}).json()
    assert first["items"] != second["items"]


def test_ingest_warning_leaves_current_filter_after_originals_are_registered(container, client, source):
    from PIL import Image

    from services.worker.main import run_worker

    Image.new("RGB", (25, 30), "red").save(source / "again.png")
    names = sorted(p.name for p in source.glob("*.png"))
    assert len(names) >= 2
    with container.store.write() as tx:
        lib = container.assets.register(tx, str(source), "Recovery fixture")
        original = container.workflows.queue(tx, lib["library_id"], catalog_only=True)
    claimed = container.jobs.claim("fixture")
    identity, token = original["job_id"], claimed["lease_token"]
    with container.store.write() as tx:
        container.jobs.item(tx, identity, token, "SCANPATH:" + names[0], "FAILED", "IMAGE_DECODE_FAILED")
        container.jobs.item(tx, identity, token, "SCANPATH:" + names[1], "SKIPPED")
        container.jobs.item(tx, identity, token, "SCANPATH:notes.txt", "SKIPPED", "UNSUPPORTED_FORMAT")
        container.jobs.checkpoint(tx, identity, token, {"processed": 3, "total": 3, "succeeded": 0, "failed": 1, "skipped": 2})
        container.jobs.finish(tx, identity, token, "PARTIAL")
    assert len(client.get("/api/system/logs", params={"q": identity, "level": "WARNING"}).json()["items"]) == 1
    assert client.get(f"/api/system/logs/jobs/{identity}/formats").json()["skipped"] == {".txt": 1}
    with container.store.write() as tx:
        container.workflows.queue(tx, lib["library_id"], catalog_only=True)
    run_worker(container, once=True)
    assert client.get("/api/system/logs", params={"q": identity, "level": "WARNING"}).json()["items"][0]["import_resolution"] == "RESOLVED"
    assert all(row.get("import_resolution") != "RESOLVED" for row in
               client.get("/api/system/logs", params={"q": identity, "level": "INFO"}).json()["items"])
    history = client.get("/api/system/logs", params={"q": identity, "level": "WARNING"}).json()["items"]
    resolved = next(row for row in history if row.get("import_resolution") == "RESOLVED")
    assert resolved["level"] == "WARNING"
    assert resolved["progress"]["done"] == resolved["progress"]["total"] == 3
    assert resolved["ingest_failures"]["groups"]["decode"] == 1
    assert {"label": "原扫描失败", "value": 1} in resolved["counts"]
    detail = client.get(f"/api/system/logs/jobs/{identity}/failures?group=decode").json()["items"][0]
    assert detail["path"] == names[0] and "完整解码" in detail["message"]
    assert "后来已入库" in resolved["title"] and not resolved["errors"]
    assert {"label": "已解决", "value": 2} in resolved["counts"]
    assert {"label": "已跳过（非导入格式）", "value": 1} in resolved["counts"]
    assert client.get("/api/system/logs", params={"level": "RESOLVED"}).json()["items"] == [resolved]


def test_logs_explain_superseded_publication_without_warning(container, client):
    from sqlalchemy import text

    with container.store.write() as tx:
        job = container.jobs.submit_tagging(
            tx, "workflows.tags.source_set_build", {"payload_version": 1, "build_id": "example"}
        )
    claimed = container.jobs.claim("fixture")
    with container.store.write() as tx:
        container.jobs.finish(tx, job["job_id"], claimed["lease_token"], "CANCELLED",
                              {"code": "SUPERSEDED", "message": "内部诊断内容"})
    reply = client.get("/api/system/logs", params={"q": "被替代", "module": "tags"}).json()
    row = reply["items"][0]
    # Older jobs can predate worker audit rows. Their fallback uses the same severity.
    with container.store.write() as tx:
        tx.connection.execute(text("DELETE FROM audit_events WHERE kind='worker.state' AND entity_id=:id"),
                              {"id": job["job_id"]})
    fallback = client.get("/api/system/logs", params={"q": "被替代", "module": "tags"}).json()["items"][0]
    assert fallback["level"] == row["level"]
    assert fallback["title"] == row["title"]
    assert row["level"] == "INFO"
    assert row["title"] == "更新标签搜索索引 · 已被替代"
    assert "搜索继续使用" in row["errors"][0]["message"]
    assert "内部诊断内容" not in str(reply)
    assert not client.get("/api/system/logs", params={"level": "WARNING", "module": "tags"}).json()["items"]


def test_activity_reports_progress_pause_and_index_visibility(container, client, source):
    from sqlalchemy import text

    with container.store.write() as tx:
        library = container.assets.register(tx, str(source), "临时合集")
        ingest = container.workflows.queue(tx, library["library_id"], catalog_only=True)
    claimed = container.jobs.claim("fixture")
    with container.store.write() as tx:
        container.jobs.checkpoint(tx, ingest["job_id"], claimed["lease_token"],
                                  {"processed": 12, "total": 24, "succeeded": 12, "internal_path": "D:/secret"})
        tag = container.jobs.submit_tagging(tx, "workflows.tags.predict", {"payload_version": 1, "run_id": "sample"})
        tx.connection.execute(text("INSERT INTO app_state(name,value) VALUES(:name,'batch')"),
                              {"name": "tag-scan-held:" + tag["job_id"]})
        publish = container.jobs.submit_tagging(
            tx, "workflows.tags.source_set_build", {"payload_version": 1, "build_id": "sample"}
        )

    response = client.get("/api/system/activity")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["totals"] == {"RUNNING": 1, "PAUSED": 1, "QUEUED": 1}
    primary, queued, paused = data["items"]
    assert primary["collection"] == "临时合集"
    assert primary["progress"] == {"done": 12, "total": 24, "unit": "项"}
    assert queued["id"] == publish["job_id"] and "发布完成后" in queued["outcome"]
    assert paused["id"] == tag["job_id"] and paused["status"] == "已暂停"
    assert data["tag_index"]["published_at"] is None
    assert "D:/secret" not in response.text


def test_scope_progress_is_live_on_latest_running_event(container, client, source):
    action = "assets.scope_prepare"
    with container.store.write() as tx:
        library = container.assets.register(tx, str(source), "范围核对")
        job = container.jobs.submit_scope(tx, library["library_id"], {"preparation_id": "test"})
        identity = job["job_id"]
        container.store.audit(tx, "worker.state", identity, {"kind": action, "state": "RUNNING"})
    claimed = container.jobs.claim("fixture")
    token = claimed["lease_token"]

    def history():
        return client.get("/api/system/logs", params={"q": identity}).json()["items"]

    for checked in (4, 9):
        with container.store.write() as tx:
            container.jobs.checkpoint(tx, identity, token, {
                "enumerated": 13, "hashed": checked, "excluded": 2, "read_bytes": 4096,
                "originals_read": 1, "reused": checked - 1,
                "internal_path": "private/file.jpg",
            })
        activity = client.get("/api/system/activity").json()["items"][0]
        assert activity["phase"] == "核对文件和扫描范围"
        assert activity["progress"] == {"done": checked + 2, "total": None, "unit": "个文件"}
        assert activity["counts"] == [
            {"label": "已发现", "value": 13}, {"label": "已核验", "value": checked}, {"label": "已跳过", "value": 2},
            {"label": "复用哈希", "value": checked - 1}, {"label": "实读原图", "value": 1},
            {"label": "实读字节", "value": 4096},
        ]
        records = history()
        live, = [row for row in records if row.get("state") == "RUNNING"]
        assert live["phase"] == activity["phase"]
        assert live["progress"] == activity["progress"]
        assert live["counts"] == activity["counts"]
        assert "private/file.jpg" not in str(records)
        assert all("progress" not in row for row in records if row is not live)

    with container.store.write() as tx:
        container.jobs.finish(tx, identity, token, "SUCCEEDED")
    records = history()
    assert not any(row.get("state") == "RUNNING" for row in records)
    completed, = [row for row in records if row["title"].endswith("已完成")]
    assert completed["progress"]["done"] == 11


def test_activity_priority_matches_worker_claim_order(container, client):
    from sqlalchemy import text

    with container.store.write() as tx:
        compaction = container.jobs.submit_thumbnail_compaction(tx, {})
        people = container.jobs.submit_people(tx, {})
        tags = container.jobs.submit_tagging(tx, "workflows.tags.predict", {"run_id": "sample"})
        publish = container.jobs.submit_tagging(tx, "workflows.tags.source_set_build",
                                               {"purpose": "collection_tag_publication"})
        for second, job in enumerate((compaction, people, tags, publish)):
            tx.connection.execute(text("UPDATE jobs SET created_at=:created WHERE job_id=:id"),
                                  {"created": f"2026-01-01T00:00:0{second}+00:00", "id": job["job_id"]})

    expected = [publish["job_id"], people["job_id"], tags["job_id"], compaction["job_id"]]
    for position, identity in enumerate(expected):
        queued = [row for row in client.get("/api/system/activity").json()["items"]
                  if row["state"] == "QUEUED"]
        assert [row["id"] for row in queued] == expected[position:]
        assert [row["id"] for row in queued if row["next_ready"]] == [identity]
        claimed = container.jobs.claim("fixture")
        assert claimed["job_id"] == identity
        with container.store.write() as tx:
            container.jobs.finish(tx, identity, claimed["lease_token"], "SUCCEEDED")


def test_activity_distinguishes_publication_review_and_thumbnail_work(container, client):
    with container.store.write() as tx:
        review = container.jobs.submit_collection_tags(tx, {"library_id": "review"})
    claim = container.jobs.claim("fixture")
    assert claim["job_id"] == review["job_id"]
    with container.store.write() as tx:
        container.jobs.checkpoint(
            tx, review["job_id"], claim["lease_token"], {"phase": "AWAITING_REVIEW"}
        )
        container.jobs.yield_claim(tx, review["job_id"], claim["lease_token"])
        planning = container.jobs.submit_collection_tags(tx, {"library_id": "planning"})
        thumbnails = container.jobs.submit_thumbnail_compaction(tx, {})

    data = client.get("/api/system/activity").json()
    assert data["totals"] == {"AWAITING_REVIEW": 1, "QUEUED": 2}
    items = {item["id"]: item for item in data["items"]}
    card = items[review["job_id"]]
    assert card["library_id"] == "review"
    assert items[planning["job_id"]]["library_id"] == "planning"
    assert items[thumbnails["job_id"]]["library_id"] is None
    assert (card["state"], card["status"], card["phase"]) == ("AWAITING_REVIEW", "待确认", "等待发布审核")
    assert card["queue_reason"] is None and not card["next_ready"]
    assert items[planning["job_id"]]["queue_reason"] is None
    assert items[thumbnails["job_id"]]["queue_reason"] == "缩略图压缩在其他就绪任务之后执行"

    with container.store.write() as tx:
        container.jobs.set_background_paused(tx, True)
    data = client.get("/api/system/activity").json()
    assert data["totals"] == {"AWAITING_REVIEW": 1, "PAUSED": 2}


def test_automatic_index_card_shows_work_separately_from_coverage(container, client):
    with container.store.write() as tx:
        publish = container.jobs.submit_tagging(
            tx, "workflows.tags.source_set_build", {"payload_version": 1, "build_id": "sample"}
        )
    claimed = container.jobs.claim("fixture")
    with container.store.write() as tx:
        container.jobs.checkpoint(tx, publish["job_id"], claimed["lease_token"], {
            "stage": "VERIFY_INDEX", "processed": 26209, "total": 26209, "coverage_assets": 26209,
            "rebuilt_chunks_this_run": 1, "directory_reused_chunks": 685, "prediction_artifacts_checked": 28,
        })
    card = client.get("/api/system/activity").json()["items"][0]
    assert card["phase"] == "校验本轮索引变化"
    assert card["progress"] is None
    assert {row["label"]: row["value"] for row in card["counts"]} == {
        "索引覆盖图片": 26209, "本轮构建块": 1, "本轮未重新读取的索引块": 685, "本轮核验预测工件": 28,
    }


def test_index_progress_counts_checked_blocks_only_while_building():
    from services.api.system_logs import _work_summary

    data = dict(stage="BUILD", total_chunks=997, chunks=900, processed=7451, total=7939,
                rebuilt_chunks_this_run=70, certified_reused_chunks=830, reused_source_rows=1888)
    summary = _work_summary("workflows.tags.source_set_build", "RUNNING", data)
    assert summary["progress"] == {"done": 900, "total": 997, "unit": "块"}
    assert {"label": "重建块内复用的图片来源对", "value": 1888} in summary["counts"]
    data.update(stage="VERIFY_INDEX", chunks=997)
    assert _work_summary("workflows.tags.source_set_build", "RUNNING", data)["progress"] is None


def test_people_progress_tracks_current_stage_and_fresh_images():
    from services.api.system_logs import _work_summary

    data = {"selected": 100, "reused": 70, "prepared": 8, "scanned": 0, "faces": 0}
    def summary(stage, state="RUNNING"):
        return _work_summary("people.scan", state, dict(data, stage=stage), people_total=100)
    assert summary("PEOPLE_PREPARE")["progress"] == {"done": 8, "total": 30, "unit": "张"}
    data.update(prepared=30, scanned=18, faces=25)
    assert summary("PEOPLE_DETECT")["progress"]["done"] == 18
    assert summary("PEOPLE_CLUSTER")["progress"] is None
    data["scanned"] = 30
    assert summary("PEOPLE_COMMIT", "SUCCEEDED")["progress"]["total"] == 30


def test_resume_summary_shows_saved_watermark_and_live_reuse():
    from services.api.system_logs import _work_summary

    checkpoint = {"stage":"PEOPLE_RESUME", "selected":50, "reused":10, "previous_prepared":32,
                  "previous_scanned":14, "prepared":3, "resumed_prepared":3}
    summary = _work_summary("people.scan", "RUNNING", checkpoint)
    assert summary["phase"] == "正在核验原图断点"
    assert summary["progress"] == {"done":32, "total":40, "unit":"张"}
    assert {"label":"本轮复用原图", "value":3} in summary["counts"]
    summary = _work_summary("people.scan", "RUNNING", checkpoint | {
        "stage":"PEOPLE_RESUME_DETECT", "resumed_detected":4, "scanned":4})
    assert summary["progress"]["done"] == 14
    assert {"label":"本轮复用检测", "value":4} in summary["counts"]


def test_ingest_progress_reports_pause_and_keeps_jobs_queued(container, client, source):
    with container.store.write() as tx:
        lib = container.assets.register(tx, str(source), "暂停入库")
        queued = container.workflows.queue(tx, lib["library_id"], catalog_only=True)
        container.jobs.set_background_paused(tx, True)
    status = client.get("/api/collections/progress").json()
    assert status["background_paused"]
    assert [(item["id"], item["state"]) for item in status["items"]] == [(queued["job_id"], "QUEUED")]


def test_global_pause_blocks_claims_and_keeps_existing_batch_pauses(container, client):
    from sqlalchemy import text

    from pvi_core.jobs.adapters.repository import SQLJobs

    with container.store.write() as tx:
        people = container.jobs.submit_people(tx, {"assets": []})
        tagging = container.jobs.submit_tagging(tx, "workflows.tags.predict", {"run_id": "fixture"})
        tx.connection.execute(text("INSERT INTO app_state(name,value) VALUES(:key,'batch')"),
                              {"key": "tag-scan-held:" + tagging["job_id"]})
    paused = client.post("/api/system/background/pause", json={}, headers={"Idempotency-Key":"pause-test"})
    assert paused.status_code == 200 and paused.json()["paused"]
    assert SQLJobs(container.store).claim("after-reopen") is None
    state = client.get("/api/system/activity").json()
    assert state["background_paused"] and state["totals"] == {"PAUSED": 2}
    assert all(item["state"] == "PAUSED" and not item["next_ready"] for item in state["items"])
    resumed = client.post("/api/system/background/resume", json={}, headers={"Idempotency-Key":"resume-test"})
    assert resumed.status_code == 200 and not resumed.json()["paused"]
    assert container.jobs.claim("resume")["job_id"] == people["job_id"]
    assert container.jobs.claim("individually-held") is None


def test_activity_explains_ingest_wait_during_people_scan(container, client, source):
    with container.store.write() as tx:
        library = container.assets.register(tx, str(source), "等待中的合集")
        people = container.jobs.submit_people(tx, {})
    job = container.jobs.claim("fixture")
    assert job["job_id"] == people["job_id"]
    with container.store.write() as tx:
        container.workflows.queue(tx, library["library_id"], catalog_only=True)
    items = client.get("/api/system/activity").json()["items"]
    ingest = next(row for row in items if row["action"] == "workflows.library_ingest")
    assert ingest["state"] == "QUEUED"
    assert "人物扫描正在运行" in ingest["queue_reason"]
    with container.store.write() as tx:
        container.jobs.finish(tx, job["job_id"], job["lease_token"], "SUCCEEDED")
    items = client.get("/api/system/activity").json()["items"]
    assert next(row for row in items if row["id"] == ingest["id"])["queue_reason"] is None
