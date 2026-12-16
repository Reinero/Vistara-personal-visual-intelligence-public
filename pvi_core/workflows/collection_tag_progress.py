"""Read-only progress of a collection tag operation."""

import json
from datetime import datetime, timedelta, timezone


def collection_progress(db, identity, cp, created, state):
    names = cp.get("names", {})
    counts = [{"label": "已核验图片", "value": cp.get("assets", 0)}]
    scope = cp.get("scope_assets")
    if scope is not None:
        counts.append({"label": "合集范围", "value": scope})
    # Each durable reference belongs to a source and a concrete execution.
    timestamp = datetime.now(timezone.utc)
    resumed = db.exec_driver_sql("SELECT max(value) FROM app_state WHERE name IN ('tag-scan-active-since','tag-worker-active-since')").scalar()
    segment = max(created, cp.get("scan_resumed_at") or created, resumed or created)
    cutoff = max(segment, (timestamp - timedelta(minutes=10)).isoformat())
    requested = db.exec_driver_sql("SELECT value FROM app_state WHERE name=?", ("tag-stage-request:"+identity,)).scalar()
    activity = None
    active_sources = set()
    if scope is not None and cp.get("phase") == "PLAN":
        # Parent PLAN persists across yields. Only a claimed step is executing.
        jobs = db.exec_driver_sql("""
            SELECT j.job_id, j.state, json_extract(i.details_json,'$.source_id')
            FROM jobs j LEFT JOIN job_items i ON i.job_id=? AND i.item_key='child:'||j.job_id
            WHERE j.job_id=? OR j.job_id IN (SELECT value FROM json_each(?))
        """, (identity, identity, json.dumps(cp.get("waiting_job_ids", [])))).all()
        active_sources = {sid for jid, live, sid in jobs if live == "RUNNING" and sid}
        if active_sources:
            activity = "正在预测标签"
        elif any(jid == identity and live == "RUNNING" for jid, live, _ in jobs):
            activity = "正在核对关联结果" if cp.get("waiting_job_ids") else "正在核验已有预测"
        elif any(jid != identity and live == "QUEUED" for jid, live, _ in jobs):
            activity = "等待关联预测调度"
        else:
            activity = "等待后台调度"
    scanning = cp.get("phase") == "PLAN" and not requested and state == "RUNNING"
    receipts = db.exec_driver_sql("""
        SELECT json_extract(i.details_json,'$.source_id'), x.asset_id, t.created_at
        FROM job_items i JOIN tag_run_prediction_refs x ON x.run_id=json_extract(i.details_json,'$.run_id')
        JOIN jobs j ON j.job_id=substr(i.item_key,7)
        LEFT JOIN tag_prediction_artifacts t ON j.updated_at>=? AND t.prediction_id=x.prediction_id
        WHERE i.job_id=? AND i.item_key BETWEEN 'child:' AND 'child;'
    """, (cutoff, identity))
    now = timestamp.timestamp()
    started = datetime.fromisoformat(segment).timestamp()
    sources = {sid: set() for sid in names}
    recent = 0
    for sid, asset, stamp in receipts:
        if sid in sources and asset not in sources[sid]:
            sources[sid].add(asset)
            if stamp is not None:
                recent += datetime.fromisoformat(stamp).timestamp() >= max(started, now - 600)
    saved = sum(map(len, sources.values()))
    counts.append({"label": "本轮各来源均已提交的图片", "value": len(set.intersection(*sources.values())) if sources else 0})
    counts.append({"label": "本轮有效预测对", "value": saved})
    coverage = {}
    ready_assets = None
    if scope is not None and names:
        coverage = dict(db.exec_driver_sql("""
            WITH members AS (
                SELECT json_extract(m.value,'$.profile_id') profile_id, json_extract(m.value,'$.source_id') sid,
                       json_extract(j.payload_json,'$.library_id') library_id
                FROM jobs j,json_each(j.payload_json,'$.context.members') m WHERE j.job_id=?
            ), ready AS (
                SELECT m.sid,x.asset_id FROM members m JOIN tag_prediction_assignments x USING(profile_id)
                WHERE x.state='READY' AND EXISTS (
                    SELECT 1 FROM asset_files f WHERE f.library_id=m.library_id AND f.asset_id=x.asset_id
                        AND (?=0 OR f.status='AVAILABLE'))
            )
            SELECT sid,count(*) FROM ready GROUP BY sid
            UNION ALL SELECT 'all',count(*) FROM (SELECT asset_id FROM ready GROUP BY asset_id
                HAVING count(*)=(SELECT count(*) FROM members))
        """, (identity, int(cp.get("available_only", False)))).all())
        ready_assets = coverage.pop('all')
        counts.append({"label": "合集各来源均已就绪（账本）", "value": ready_assets})
    initial = cp.get("initial_ready_estimate", {})
    remaining = 0
    for sid, assets in sources.items():
        name = names[sid] + " · "
        t = cp.get("totals", {}).get(sid, {})
        for label, value in (("本轮完成", len(assets)), ("核验已有", t.get("ready", 0)),
                             ("排除", t.get("excluded", 0)), ("失败", t.get("failed", 0) + t.get("prediction_failed", 0))):
            counts.append({"label": name + label, "value": value})
        if sid in initial and scope is not None:
            gap = max(0, scope - max(initial[sid], t.get("ready", 0)) - t.get("linked", 0) - t.get("excluded", 0))
            counts.extend([{"label": name + "初始已有（估计）", "value": initial[sid]},
                           {"label": name + "待补范围（估计）", "value": gap}])
            left = max(0, gap - len(assets))
            counts.append({"label": name + "预计剩余", "value": left})
            remaining += left
    elapsed = max(1, now - started)
    rate = recent * 60 / min(elapsed, 600)
    note = f"近期 {rate:.1f} 对/分钟" if scanning and recent >= 24 and elapsed >= 60 else "正在估算"
    if not saved:
        note = f"已核验 {cp.get('assets', 0):,} 张"
        if scanning and segment == created and elapsed >= 30 and cp.get("assets"):
            note += f" · {cp['assets'] * 60 / elapsed:.0f} 张/分钟"
    eta = None
    if sources and initial.keys() == sources.keys():
        counts.append({"label": "预计剩余预测对", "value": remaining})
        if scanning and elapsed >= 60 and recent >= 24 and remaining:
            eta = round(remaining / rate)
            note += f" · 预计剩余 {eta} 分钟"
    if cp.get("stage_id") or requested or state == "PAUSED":
        note = ""
    if not cp.get("publication_job") and state in ("RUNNING","PAUSED","AWAITING_REVIEW"):
        unchanged = db.exec_driver_sql("""SELECT a.projection_id IS coalesce(json_extract(j.checkpoint_json,'$.projection'),json_extract(j.payload_json,'$.projection'))
            FROM jobs j JOIN tag_source_active a ON a.singleton=1 WHERE j.job_id=?""", (identity,)).scalar()
        if unchanged:
            counts.append({"label": "本轮已保存待审核", "value": max(0, saved-cp.get("published_run_pairs",0))})
            if cp.get("historical_gaps"):
                counts.append({"label": "核验发现的历史待发布预测", "value": cp["historical_gaps"]})
    stages = {"REVIEW":"正在准备阶段审核", "AWAITING_REVIEW":"等待阶段发布确认", "SUBMIT":"复核阶段发布快照",
              "PUBLISHING":"正在构建阶段索引", "REVIEW_FAILED":"阶段审核需要复核"}
    overview = dict(rate=round(rate, 1) if scanning and elapsed >= 60 and recent >= 24 else None,
                    eta_minutes=eta, verified=cp.get("assets", 0), scope=scope, ready=ready_assets, saved=saved, models=[
        dict(name=name, ready=coverage.get(sid, 0), existing=initial.get(sid),
             saved=len(sources[sid]), executing=sid in active_sources) for sid, name in names.items()
    ], stage=activity
        if cp.get("phase") == "PLAN" else stages.get(cp.get("phase")) if cp.get("stage_id") else None,
        historical_pending=cp.get("historical_gaps", 0), can_review=cp.get("phase") == "PLAN" and not requested, preparing=bool(requested),
        pending=max(0,saved-cp.get("published_run_pairs",0)) if any(c["label"] == "本轮已保存待审核" for c in counts) else None)
    return {"counts": counts, "phase": note, "overview": overview}
