"""Local user-visible audit and worker activity without request payload disclosure."""

import json
from typing import Literal

from fastapi import Query
from sqlalchemy import text

from pvi_core.jobs.public import COLLECTION_FOLLOWUP
from pvi_core.workflows.collection_missing_cleanup import ACTION as MISSING_CLEANUP

REASONS = {
    "PIXEL_LIMIT_EXCEEDED": "图片像素超过本项目的入库上限，请检查图像尺寸或项目限额。",
    "IMAGE_DECODE_FAILED": "图片无法解码，请确认原图能正常打开，再重试失败项。",
    "ASSET_FILE_MISSING": "找不到原文件，请确认磁盘已连接且路径有效。",
    "CHANGED_DURING_READ": "文件在读取过程中发生变化，请等写入结束后重试。",
    "ASSET_CONTENT_CHANGED": "原文件内容有变动，请重新扫描该合集。",
    "FILE_TOO_LARGE": "文件超过本项目的大小上限，请检查文件或项目限额。",
    "DIRECTORY_ENUMERATION_INCOMPLETE": "部分目录无法读取，请检查磁盘是否已连接及目录权限。",
    "PATH_OUTSIDE_LIBRARY": "文件已不在登记目录中，请检查移动、重命名或链接。",
    "DISK_FULL": "磁盘余量不足，请释放空间后继续。",
    "TASK_FAILED": "后台步骤未完成，请查看错误码和关联任务。",
    "SOURCE_SET_NOT_ACTIVE": "当前未启用标签预测模型，无法为入库图片自动打标。",
    "PEOPLE_RUNTIME_UNAVAILABLE": "本机人脸扫描运行环境不可用。",
    "SOURCE_PUBLICATION_CAPACITY_EXCEEDED": "标签索引更新所需资源不足，请释放资源后重试。",
    "SUPERSEDED": "建立任务时的索引版本已变化，本次更新已作废。搜索继续使用当前已发布的索引。",
    "SELECTION_STALE": "任务开始后图片或合集有变动。本次结果没有发布，请重新选择范围。",
    "TASK_CANCELLED": "本次任务已停止，已完成的记录会按任务规则保留。",
    "CAPABILITY_DISABLED": "本次任务所需功能已关闭，现有已发布结果仍保留。",
    "LEASE_EXHAUSTED": "后台多次中断，任务已停止。重新打开图库并检查任务状态。",
}
ACTIONS = {
    "workflows.library_ingest": "扫描入库",
    COLLECTION_FOLLOWUP: "安排入库后的自动处理",
    "workflows.scoped_ingest": "按范围入库",
    "workflows.tags.predict": "模型打标",
    "workflows.tags.source_set_build": "更新标签搜索索引",
    "workflows.tags.project": "重建标签搜索索引",
    "workflows.tags.legacy_import": "导入已有标签",
    "assets.scope_prepare": "核对扫描范围",
    "workflows.rebuild_visual": "重建视觉索引",
    "assets.selection_prepare": "准备图片选区",
    "assets.member_selection_prepare": "准备相册选区",
    "assets.organization_batch": "批量整理图片",
    "collections.manual_members": "更新精选集",
    "evaluation.annotation.prepare": "准备标注样本",
    "evaluation.annotation.candidates": "计算评测候选",
    "workflows.annotation.rank": "生成评测排序",
    "workflows.annotation.report": "生成评测报告",
    "workflows.retrieval.sealed": "运行检索评测",
    "people.edit": "调整人物组",
    "people.move_files": "按人物组移动文件",
    "libraries.rename": "重命名合集",
    MISSING_CLEANUP: "清理缺失图片",
    "assets.rename": "重命名原图",
    "assets.delete_file": "删除原文件",
    "libraries.automation": "更新合集自动处理设置",
    "assets.organization": "更新图片收藏、评分或备注",
    "assets.root_relocation": "更新图库登记路径",
    "tags.concept.create": "添加标签概念",
    "tags.alias.retract": "撤销标签别名",
    "tags.correct": "更正标签",
    "tags.run.queue": "提交标签处理任务",
    "tags.source.state": "更新标签来源状态",
    "tags.source_set.register": "登记标签来源集合",
    "tags.projection.reclaim": "回收旧标签索引",
    "tags.collection_cleanup": "清理标签预测",
    "people.scan": "扫描人物",
    "assets.rendition_prepare": "生成预览",
}
STATES = {
    "QUEUED": "已排队", "RUNNING": "运行中", "SUCCEEDED": "已完成",
    "PARTIAL": "部分成功", "FAILED": "失败", "CANCELLED": "已取消",
    "PAUSED": "已暂停",
}
STAGES = {
    "SCAN": "读取并登记图片",
    "SCOPE_PREPARE": "核对文件和扫描范围",
    "VERIFY": "核对扫描输入和模型环境",
    "PREDICT": "读取图片并运行标签模型",
    "IMPORT": "读取已有标签",
    "PUBLISH": "收尾并更新可搜索结果",
    "BUILD": "逐批整理标签和索引数据",
    "VERIFY_INDEX": "校验已整理结果并生成查询索引",
    "PROJECTION": "整理标签和搜索索引",
    "PEOPLE": "扫描和整理人脸",
    "RENDITION": "生成适屏预览",
    "FREEZE": "核对并保存图片选区",
    "ORGANIZE": "写入图片整理记录",
    "MEMBERS": "更新精选集成员",
    "ENCODE": "读取图片并计算视觉特征",
    "INDEX": "写入视觉索引",
}
DEFAULT_STAGE = {
    "workflows.library_ingest": "SCAN", "workflows.scoped_ingest": "SCAN",
    "workflows.tags.predict": "VERIFY", "workflows.tags.legacy_import": "IMPORT",
    "workflows.tags.source_set_build": "PROJECTION", "workflows.tags.project": "PROJECTION",
    "people.scan": "PEOPLE", "assets.scope_prepare": "SCOPE_PREPARE",
    "assets.rendition_prepare": "RENDITION", "assets.selection_prepare": "FREEZE",
    "assets.member_selection_prepare": "FREEZE", "assets.organization_batch": "ORGANIZE",
    "collections.manual_members": "MEMBERS", "workflows.rebuild_visual": "ENCODE",
}
SOURCE_BUILD = "workflows.tags.source_set_build"
TAG_INDEX_KINDS = {SOURCE_BUILD, "workflows.tags.project"}
COUNTS = (
    ("discovered", "已发现"), ("succeeded", "成功"), ("failed", "失败"), ("reused", "复用"),
    ("skipped", "跳过"), ("new", "新增"), ("faces", "人脸"), ("chunks", "已整理批次"),
    ("missing", "标记缺失"), ("tags_queued", "已安排标签预测"), ("people_queued", "已安排人脸扫描"),
)
ACTIVE_LIMIT = 24
MODULES = {
    "library": "图库与入库", "tags": "标签与模型", "people": "人物",
    "assets": "图像与组织", "albums": "相册", "evaluation": "评测", "system": "系统与其他",
}
FILTERS = """
  CASE
    WHEN action in ('workflows.library_ingest','workflows.scoped_ingest','workflows.collection_followup') OR action LIKE 'collection%' OR action LIKE 'ingest%' OR action LIKE 'libraries.%' THEN 'library'
    WHEN action LIKE 'workflows.tags.%' OR action LIKE 'tags.%' OR action LIKE 'tagger.%' OR action='workflows.rebuild_visual' THEN 'tags'
    WHEN action LIKE 'people.%' THEN 'people'
    WHEN action LIKE 'asset%' OR action LIKE 'organization%' THEN 'assets'
    WHEN action LIKE '%album%' THEN 'albums'
    WHEN action LIKE 'evaluation%' OR action LIKE 'annotation%' OR action LIKE 'retrieval.%' THEN 'evaluation'
    ELSE 'system'
  END
"""


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _checkpoint(raw):
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _work_summary(action, state, data, *, source_batches=None, people_total=None, cleanup_index=False):
    phase = None
    if state == "PAUSED":
        phase = "标签扫描已暂停，等待恢复"
    elif state == "QUEUED":
        phase = "等待后台调度"
    elif state == "RUNNING":
        stage = data.get("stage")
        phase = STAGES.get(stage if isinstance(stage, str) else DEFAULT_STAGE.get(action), "正在处理")
    done, total = _count(data.get("processed")), _count(data.get("total"))
    if action == "people.scan":
        done, total = _count(data.get("scanned")), _count(people_total)
    elif action in {"workflows.library_ingest", "workflows.scoped_ingest"} and done is None:
        parts = [_count(data.get(name)) for name in ("succeeded", "failed", "skipped")]
        if any(part is not None for part in parts):
            done = sum(part or 0 for part in parts)
    counts = [{"label": label, "value": value}
              for key, label in COUNTS
              if (value := _count(data.get(key))) is not None and (value or key not in {"failed", "skipped"})]
    if source_batches and "chunks" not in data:
        counts.append({"label": "已整理批次", "value": source_batches})
    progress = None if done is None else {
        "done": done, "total": total if total and total >= done else None,
        "unit": "张" if action in TAG_INDEX_KINDS | {
            "people.scan", "workflows.tags.predict", "workflows.tags.legacy_import",
        } else "项",
    }
    outcome = None
    if action in TAG_INDEX_KINDS:
        if data.get("search_updated") is True and state == "SUCCEEDED":
            outcome = "本次更新已发布，搜索可使用新索引。"
        elif state in {"QUEUED", "RUNNING"}:
            outcome = "发布完成后，新索引才会用于搜索。"
    elif action in {"workflows.tags.predict", "workflows.tags.legacy_import"} and state in {"SUCCEEDED", "PARTIAL"}:
        outcome = ("本次任务已更新标签搜索索引。" if data.get("search_updated") is True
                   else "预测记录已处理，搜索结果以已发布的标签索引为准。")
    if cleanup_index:
        outcome = ("已发布清理后的搜索索引。模型推理任务为 0。"
                   if state == "SUCCEEDED" else "仅更新搜索索引。模型推理任务为 0。")
    return {"phase": phase, "progress": progress, "counts": counts, "outcome": outcome}


def register_system_logs(app, container):
    @app.get("/api/system/activity")
    def activity():
        with container.store.read() as tx:
            db = tx.connection
            totals = {row.state: row.amount for row in db.execute(text("""
                SELECT CASE WHEN j.state='QUEUED' AND h.name IS NOT NULL THEN 'PAUSED' ELSE j.state END AS state,
                       COUNT(*) AS amount
                FROM jobs j LEFT JOIN app_state h ON h.name='tag-scan-held:'||j.job_id
                WHERE j.state IN ('QUEUED','RUNNING') GROUP BY 1
            """))}
            rows = db.execute(text("""
                WITH selected AS (
                    SELECT j.job_id,j.kind,
                           CASE WHEN j.state='QUEUED' AND h.name IS NOT NULL THEN 'PAUSED' ELSE j.state END AS live_state,
                           j.created_at,j.updated_at,j.checkpoint_json,
                           COALESCE(j.library_id,json_extract(j.payload_json,'$.library_id'),
                                    json_extract(j.payload_json,'$.auto_library_id')) AS library_id,
                           json_type(j.payload_json,'$.changes')='object' AS automatic_sync,
                           json_extract(j.payload_json,'$.purpose')='collection_tag_cleanup' AS cleanup_index,
                           CASE WHEN j.kind='people.scan' AND json_valid(j.payload_json)
                                THEN json_array_length(j.payload_json,'$.assets') END AS people_total
                    FROM jobs j LEFT JOIN app_state h ON h.name='tag-scan-held:'||j.job_id
                    WHERE j.state IN ('QUEUED','RUNNING')
                    ORDER BY j.state='RUNNING' DESC, h.name IS NOT NULL, j.created_at,j.job_id LIMIT :limit
                )
                SELECT s.*, l.display_name AS collection,
                       CASE WHEN s.kind IN ('workflows.tags.source_set_build','workflows.tags.predict') THEN
                           (SELECT MAX(p.count) FROM tag_source_builds b JOIN tag_source_progress p USING(build_id)
                            WHERE b.job_id=s.job_id)
                       END AS source_batches
                FROM selected s LEFT JOIN libraries l USING(library_id)
                ORDER BY s.live_state='RUNNING' DESC, s.live_state='PAUSED', s.created_at,s.job_id
            """), {"limit": ACTIVE_LIMIT}).mappings().all()
            projection = db.execute(text("""
                SELECT p.created_at FROM tag_projections p
                WHERE p.projection_id=COALESCE(
                    (SELECT projection_id FROM tag_source_active WHERE singleton=1),
                    (SELECT projection_id FROM tag_active WHERE singleton=1))
            """)).scalar()
        items = [{
            "id": row["job_id"], "action": row["kind"],
            "title": ("清理标签后的索引更新" if row["cleanup_index"] else
                      "自动同步合集" if row["automatic_sync"] else ACTIONS.get(row["kind"], "后台任务")),
            "state": row["live_state"],
            "status": STATES[row["live_state"]], "collection": row["collection"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            **_work_summary(row["kind"], row["live_state"], _checkpoint(row["checkpoint_json"]),
                            source_batches=row["source_batches"], people_total=row["people_total"],
                            cleanup_index=row["cleanup_index"]),
        } for row in rows]
        return {"items": items, "totals": totals, "worker_online": container.store.worker_online(),
                "tag_index": {"published_at": projection}}

    @app.get("/api/system/logs")
    def logs(
        module: Literal["all", "library", "tags", "people", "assets", "albums", "evaluation", "system"] = "all",
        level: Literal["all", "INFO", "WARNING", "ERROR"] = "all",
        before: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=40, ge=1, le=100),
        q: str = Query(default="", max_length=120),
    ):
        keyword = q.strip().casefold()
        actions = [key for key, label in ACTIONS.items() if keyword in label.casefold()]
        statuses = [key for key, label in STATES.items() if keyword in label.casefold()]
        reason_codes = [code for code, label in REASONS.items() if keyword in label.casefold()]
        if keyword and keyword in "已被替代":
            reason_codes.append("SUPERSEDED")
        with container.store.read() as tx:
            rows = tx.connection.execute(text("""
                WITH events AS (
                    SELECT created_at AS at, 'a:'||printf('%020d',event_seq) AS key,
                           CASE WHEN kind='worker.state' THEN json_extract(data_json,'$.kind') ELSE kind END AS action,
                           entity_id, json_extract(data_json,'$.state') AS status,
                           json_extract(data_json,'$.code') AS error_code,
                           CASE WHEN kind IN (:cleanup,'tags.collection_cleanup') THEN data_json END AS cleanup,
                           CASE WHEN kind IN (:cleanup,'tags.collection_cleanup')
                                     AND json_extract(data_json,'$.state')='PARTIAL' THEN 'WARNING'
                                WHEN kind='worker.state' AND json_extract(data_json,'$.state')='FAILED' THEN 'ERROR'
                                WHEN kind='worker.state' AND json_extract(data_json,'$.code')='SUPERSEDED' THEN 'INFO'
                                WHEN kind='worker.state' AND json_extract(data_json,'$.state') IN ('PARTIAL','CANCELLED') THEN 'WARNING'
                                ELSE 'INFO' END AS severity
                    FROM audit_events WHERE local_user_id=:user
                    UNION ALL
                    SELECT created_at,'q:'||job_id,kind,job_id,'QUEUED',NULL,NULL,'INFO' FROM jobs
                    UNION ALL
                    SELECT updated_at,'j:'||j.job_id,kind,j.job_id,state,json_extract(error_json,'$.code'),NULL,
                           CASE WHEN state='FAILED' THEN 'ERROR'
                                WHEN json_extract(error_json,'$.code')='SUPERSEDED' THEN 'INFO'
                                WHEN state IN ('PARTIAL','CANCELLED') THEN 'WARNING' ELSE 'INFO' END
                    FROM jobs j WHERE state!='QUEUED' AND NOT EXISTS(
                        SELECT 1 FROM audit_events a WHERE a.entity_id=j.job_id AND a.kind='worker.state'
                    )
                ),
                classified AS (SELECT *, at||'|'||key AS cursor, """ + FILTERS + """ AS module FROM events)
                SELECT * FROM classified
                WHERE (:module='all' OR module=:module) AND (:level='all' OR severity=:level)
                  AND (:before IS NULL OR cursor<:before)
                  AND (:keyword='' OR instr(lower(coalesce(action,'')),:keyword)>0
                       OR instr(lower(coalesce(entity_id,'')),:keyword)>0
                       OR instr(lower(coalesce(error_code,'')),:keyword)>0
                       OR action IN (SELECT value FROM json_each(:actions))
                       OR status IN (SELECT value FROM json_each(:statuses))
                       OR error_code IN (SELECT value FROM json_each(:reasons)))
                ORDER BY cursor DESC LIMIT :size
            """), {"user": container.store.local_user(tx), "module": module,
                   "level": level, "before": before, "size": limit + 1, "keyword": keyword,
                   "actions": json.dumps(actions), "statuses": json.dumps(statuses),
                   "reasons": json.dumps(reason_codes), "cleanup": MISSING_CLEANUP}).mappings().all()
            job_ids = json.dumps(list({row["entity_id"] for row in rows[:limit]}))
            jobs = {row.job_id: row for row in tx.connection.execute(text("""
                SELECT j.job_id,j.state,j.checkpoint_json,l.display_name AS collection,
                       json_type(j.payload_json,'$.changes')='object' AS automatic_sync,
                       json_extract(j.payload_json,'$.purpose')='collection_tag_cleanup' AS cleanup_index
                FROM jobs j LEFT JOIN libraries l ON l.library_id=COALESCE(
                    j.library_id,json_extract(j.payload_json,'$.library_id'),json_extract(j.payload_json,'$.auto_library_id'))
                WHERE j.job_id IN (SELECT value FROM json_each(:ids))
            """), {"ids": job_ids})}
            items = []
            for r in rows[:limit]:
                errors = []
                if r["status"] in {"FAILED", "PARTIAL"}:
                    failures = tx.connection.execute(text(
                        "SELECT coalesce(error_code,'TASK_FAILED'),count(*) FROM job_items "
                        "WHERE job_id=:id AND state='FAILED' GROUP BY error_code ORDER BY count(*) DESC LIMIT 8"
                    ), {"id": r["entity_id"]}).all()
                    errors = [{"code": code, "count": count, "message": REASONS.get(code, "请查看关联任务和错误码。")}
                              for code, count in failures]
                if not errors and r["error_code"]:
                    code = r["error_code"]
                    errors = [{"code": code, "message": REASONS.get(code, "请查看关联任务和错误码。")}]
                job = jobs.get(r["entity_id"])
                action = ACTIONS.get(r["action"], "后台任务" if job else MODULES[r["module"]] + "操作")
                if job and job.cleanup_index:
                    action = "清理标签后的索引更新"
                elif job and job.automatic_sync:
                    action = "自动同步合集"
                status = "已被替代" if r["error_code"] == "SUPERSEDED" else STATES.get(r["status"])
                title = f"{action} · {status}" if status else action
                work = _work_summary(r["action"], r["status"], _checkpoint(job.checkpoint_json),
                                     cleanup_index=job.cleanup_index) if (
                    job and ((r["status"] == job.state and job.state in {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"})
                             or job.cleanup_index)
                ) else {}
                cleanup = _checkpoint(r["cleanup"])
                collection = job.collection if job else cleanup.get("collection")
                if r["action"] == "tags.collection_cleanup":
                    work = {
                        "counts": [
                            {"label": "清除当前预测的图片", "value": cleanup["tagged_assets"]},
                            {"label": "保留历史预测", "value": cleanup["retained_results"]},
                        ],
                        "outcome": f"净释放 {cleanup['released_bytes']:,} 字节。模型推理任务为 0。"
                                   + (f" 仍有 {cleanup['pending_reclaim_bytes']:,} 字节待回收。"
                                      if cleanup["pending_reclaim_bytes"] else ""),
                        "released_bytes": cleanup["released_bytes"],
                    }
                elif cleanup:
                    result = cleanup["result"]
                    work = {
                        "counts": [
                            {"label": "清理缺失图片登记", "value": cleanup["missing_files"]},
                            {"label": "删除缓存文件", "value": result["removed_cache_files"]},
                        ],
                        "outcome": f"实际释放缓存空间 {result['released_bytes']:,} 字节。"
                                   + (f" 还有 {result['pending_cache_files']} 个缓存文件待清理。"
                                      if result["pending_cache_files"] else ""),
                        "released_bytes": result["released_bytes"],
                    }
                items.append({"key": r["key"], "at": r["at"], "module": r["module"], "level": r["severity"], "title": title,
                              "action": r["action"], "id": r["entity_id"], "errors": errors,
                              "collection": collection, **work})
        return {"items": items, "modules": MODULES, "next": rows[limit-1]["cursor"] if len(rows)>limit else None}
