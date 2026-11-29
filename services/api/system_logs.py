"""Local user-visible audit and worker activity without request payload disclosure."""

import json
from typing import Literal

from fastapi import Query
from sqlalchemy import text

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
    "SOURCE_PUBLICATION_CAPACITY_EXCEEDED": "来源发布所需资源不足，请释放资源后重试。",
}
ACTIONS = {
    "workflows.library_ingest": "扫描入库",
    "workflows.scoped_ingest": "按范围入库",
    "workflows.tags.predict": "模型打标",
    "workflows.tags.source_set_build": "发布来源投影",
    "people.scan": "扫描人物",
    "assets.rendition_prepare": "生成预览",
}
STATES = {
    "QUEUED": "已排队", "RUNNING": "运行中", "SUCCEEDED": "已完成",
    "PARTIAL": "部分成功", "FAILED": "失败", "CANCELLED": "已取消",
}
MODULES = {
    "library": "图库与入库", "tags": "标签与模型", "people": "人物",
    "assets": "图像与组织", "albums": "相册", "evaluation": "评测", "system": "系统与其他",
}
FILTERS = """
  CASE
    WHEN action in ('workflows.library_ingest','workflows.scoped_ingest') OR action LIKE 'collection%' OR action LIKE 'ingest%' THEN 'library'
    WHEN action LIKE 'workflows.tags.%' OR action LIKE 'tags.%' OR action LIKE 'tagger.%' OR action='workflows.rebuild_visual' THEN 'tags'
    WHEN action LIKE 'people.%' THEN 'people'
    WHEN action LIKE 'asset%' OR action LIKE 'organization%' THEN 'assets'
    WHEN action LIKE '%album%' THEN 'albums'
    WHEN action LIKE 'evaluation%' OR action LIKE 'annotation%' OR action LIKE 'retrieval.%' THEN 'evaluation'
    ELSE 'system'
  END
"""


def register_system_logs(app, container):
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
        with container.store.read() as tx:
            rows = tx.connection.execute(text("""
                WITH events AS (
                    SELECT created_at AS at, 'a:'||printf('%020d',event_seq) AS key,
                           CASE WHEN kind='worker.state' THEN json_extract(data_json,'$.kind') ELSE kind END AS action,
                           entity_id, json_extract(data_json,'$.state') AS status,
                           json_extract(data_json,'$.code') AS error_code,
                           CASE WHEN kind='worker.state' AND json_extract(data_json,'$.state')='FAILED' THEN 'ERROR'
                                WHEN kind='worker.state' AND json_extract(data_json,'$.state') IN ('PARTIAL','CANCELLED') THEN 'WARNING'
                                ELSE 'INFO' END AS severity
                    FROM audit_events WHERE local_user_id=:user
                    UNION ALL
                    SELECT created_at,'q:'||job_id,kind,job_id,'QUEUED',NULL,'INFO' FROM jobs
                    UNION ALL
                    SELECT updated_at,'j:'||j.job_id,kind,j.job_id,state,json_extract(error_json,'$.code'),
                           CASE WHEN state='FAILED' THEN 'ERROR'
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
                       OR status IN (SELECT value FROM json_each(:statuses)))
                ORDER BY cursor DESC LIMIT :size
            """), {"user": container.store.local_user(tx), "module": module,
                   "level": level, "before": before, "size": limit + 1, "keyword": keyword,
                   "actions": json.dumps(actions), "statuses": json.dumps(statuses)}).mappings().all()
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
                action = ACTIONS.get(r["action"], r["action"])
                title = f"{action} · {STATES[r['status']]}" if r["status"] in STATES else action
                items.append({"at": r["at"], "module": r["module"], "level": r["severity"], "title": title,
                              "action": r["action"], "id": r["entity_id"], "errors": errors})
        return {"items": items, "modules": MODULES, "next": rows[limit-1]["cursor"] if len(rows)>limit else None}
