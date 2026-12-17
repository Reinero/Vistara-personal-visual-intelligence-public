"""Local user-visible audit and worker activity without request payload disclosure."""

import json
from collections import Counter
from pathlib import PureWindowsPath
from typing import Literal
from uuid import UUID

from fastapi import Query, Request
from sqlalchemy import text

from pvi_core.assets.ingest_diagnostics import failure_message
from pvi_core.assets.raster import EXTENSIONS
from pvi_core.jobs import paused_permit
from pvi_core.jobs.adapters.repository import QUEUE_PRIORITY
from pvi_core.jobs.ingest_failures import FailureGroup
from pvi_core.jobs.public import COLLECTION_FOLLOWUP
from pvi_core.kernel.tag_types import require
from pvi_core.workflows.collection_automation import retry_tag_followup, tag_preflight_failed
from pvi_core.workflows.collection_missing_cleanup import ACTION as MISSING_CLEANUP
from pvi_core.workflows.collection_tag_progress import collection_progress
from pvi_core.workflows.tag_publication_pending import matches_pointer, pending_asset_count, read_pending
from services.api.collection_failures import (
    EXPECTED_IMPORT_SKIP,
    UNRESOLVED_IMPORT_ITEM,
    failure_file,
    failure_groups,
    import_issue_counts,
    list_failures,
)

REASONS = {
    "MANUAL_REPLAN_REQUIRED": "GPU 执行受阻，本批补扫不能中途切换到 CPU。已保存的结果保留，重新补扫可继续处理剩余图片。",
    "MODEL_GPU_PRESSURE": "显卡余量不足或无法核验。",
    "MODEL_GPU_UNAVAILABLE": "模型无法使用 GPU。",
    "PREDICTOR_RESOURCE_EXHAUSTED": "模型运行时资源耗尽。",
    "TAG_ITEMS_FAILED": "本批部分图片未完成，请查看逐项失败原因。",
    "ASSET_UNAVAILABLE": "原图不可用或已隐藏。",
    "BYTE_BUDGET": "本页预测文件超过校验读取上限，未能确认覆盖。",
    "SERVICE_RESTART": "服务重启后重新核对已保存的检测成果。",
    "LEASE_EXPIRED": "人物扫描未及时续租，已保留有效回执。",
    "PEOPLE_MODEL_FAILED": "人物检测或特征提取失败，请检查模型和图片。",
    "PEOPLE_PROCESS_EXITED": "人物计算进程提前退出，请检查运行环境和资源。",
    "PEOPLE_CLUSTER_FAILED": "人物聚类失败，已保留检测成果和上一版分组。",
    "PEOPLE_CAPACITY_EXCEEDED": "人物扫描已到达资源上限，已保留检测成果。",
    "RASTER_DECODER_UNAVAILABLE": "找不到 ImageMagick 7。请从官网安装 Windows x64 版，确认 magick -version 可用，完全退出并重新打开客户端，再仅重试本组。",
    "PIXEL_LIMIT_EXCEEDED": "图片像素超过本项目的入库上限，请检查图像尺寸或项目限额。",
    "IMAGE_DECODE_FAILED": "入库器未能完整解码图片。查看器可能容忍截断或编码异常；可从可靠来源恢复文件后重试。",
    "ASSET_FILE_MISSING": "找不到原文件，请确认磁盘已连接且路径有效。",
    "CHANGED_DURING_READ": "文件在读取过程中发生变化，请等写入结束后重试。",
    "ASSET_CONTENT_CHANGED": "原文件内容有变动，请重新扫描该合集。",
    "FILE_TOO_LARGE": "文件超过本项目的大小上限，请检查文件或项目限额。",
    "DIRECTORY_ENUMERATION_INCOMPLETE": "部分目录无法读取，请检查磁盘是否已连接及目录权限。",
    "PATH_OUTSIDE_LIBRARY": "文件已不在登记目录中，请检查移动、重命名或链接。",
    "DISK_FULL": "磁盘余量不足，请释放空间后继续。",
    "TASK_FAILED": "后台步骤未完成，请查看错误码和关联任务。",
    "MODEL_PROCESS_UNAVAILABLE": "本次打标的模型环境检查未通过。",
    "MODEL_CHECK_BUSY": "模型环境检查正在运行，稍后可重试。",
    "MODEL_CHECK_TIMEOUT": "模型环境检查超时，已保存其他来源的结果。",
    "MODEL_PROCESS_EXITED": "模型进程异常退出，已保存的预测结果仍可复用。",
    "PENDING_OWNERSHIP_UNKNOWN": "待处理指派缺少可核验的执行归属。",
    "SOURCE_SET_NOT_ACTIVE": "当前未启用标签预测模型，无法为入库图片自动打标。",
    "PEOPLE_RUNTIME_UNAVAILABLE": "本机人脸扫描运行环境不可用。",
    "PEOPLE_HOST_PACKAGES": "主程序的图片解码或文件锁组件缺失或版本不匹配，请修复安装后重试人物扫描。",
    "SOURCE_PUBLICATION_CAPACITY_EXCEEDED": "标签索引更新所需资源不足，请释放资源后重试。",
    "SUPERSEDED": "建立任务时的索引版本已变化，本次更新已作废。搜索继续使用当前已发布的索引。",
    "SELECTION_STALE": "任务开始后图片或合集有变动。本次结果没有发布，请重新选择范围。",
    "TASK_CANCELLED": "本次任务已停止，已完成的记录会按任务规则保留。",
    "CAPABILITY_DISABLED": "本次任务所需功能已关闭，现有已发布结果仍保留。",
    "LEASE_EXHAUSTED": "后台多次中断，任务已停止。重新打开图库并检查任务状态。",
}
ACTIONS = {
    "jobs.paused_permit": "指定任务限时放行",
    "jobs.paused_claim": "暂停中按授权执行",
    "workflows.tags.collection_complete": "精准补扫标签",
    "workflows.library_ingest": "扫描入库",
    "assets.thumbnail_compaction": "压缩缩略图",
    "assets.digikam_thumbnail_reuse": "复用已有 digiKam 缩略图",
    "workflows.digikam_import": "导入 digiKam 合集清单和标签",
    "workflows.collection_missing_cleanup": "清理缺失文件",
    "workflows.collection_remove": "移除合集",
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
    "PAUSED": "已暂停", "AWAITING_REVIEW": "待确认",
}
ACTIVITY_STATE = """CASE
    WHEN j.state='QUEUED' AND j.kind='workflows.tags.collection_complete'
        AND json_extract(j.checkpoint_json,'$.phase')='AWAITING_REVIEW' THEN 'AWAITING_REVIEW'
    WHEN j.job_id IN (SELECT value FROM json_each(:executing)) THEN 'RUNNING'
    WHEN j.state='QUEUED' AND (:held OR h.name IS NOT NULL) THEN 'PAUSED'
    WHEN j.state='QUEUED' AND j.kind='workflows.tags.collection_complete'
        AND json_extract(j.checkpoint_json,'$.phase') IS NOT NULL THEN 'RUNNING'
    ELSE j.state END"""
VISIBLE_ACTIVITY = """(j.kind NOT IN ('workflows.tags.predict','workflows.tags.source_set_build') OR NOT EXISTS (
    SELECT 1 FROM jobs parent JOIN job_items link ON link.job_id=parent.job_id
    AND link.item_key='child:'||j.job_id WHERE parent.state IN ('QUEUED','RUNNING')
    AND parent.kind='workflows.tags.collection_complete'))"""
THUMBNAIL_QUEUE_NOTES = {
    "assets.digikam_thumbnail_reuse": "匹配已有缩略图后再压缩本地缓存",
    "assets.thumbnail_compaction": "缩略图压缩在其他就绪任务之后执行",
}
STAGES = {
    "REMOVE": "复核移除范围并清理合集", "FOLLOWUP": "安排合集后续任务",
    "SCAN": "读取并登记图片",
    "SCOPE_PREPARE": "核对文件和扫描范围",
    "VERIFY": "核对扫描输入和模型环境",
    "PREDICT": "读取图片并运行标签模型",
    "IMPORT": "读取已有标签",
    "PUBLISH": "收尾并更新可搜索结果",
    "BUILD": "逐批整理标签和索引数据",
    "VERIFY_INDEX": "校验已整理结果并生成查询索引",
    "PROJECTION": "整理标签和搜索索引",
    "DIGIKAM_LOOKUP": "读取图库登记", "DIGIKAM_MATCH": "匹配 digiKam 扫描清单",
    "DIGIKAM_METADATA": "核对标签、评分和说明",
    "PEOPLE_RESUME_SELECT": "接续任务，核对所选图片", "PEOPLE_RESUME": "正在核验原图断点",
    "PEOPLE_RESUME_DETECT": "正在核验检测断点",
    "PEOPLE_SOURCE": "核对原图位置和检测断点",
    "PEOPLE_SELECT": "核对所选图片", "PEOPLE_PREPARE": "校验并准备原图",
    "PEOPLE_DETECT": "检测人脸并提取特征", "PEOPLE_CLUSTER": "计算人物聚类",
    "PEOPLE_INDEX_BUILD": "正在构建和校验人物候选索引",
    "PEOPLE_COMMIT": "写入人物结果",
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
    "workflows.digikam_import": "DIGIKAM_LOOKUP", "workflows.collection_remove": "REMOVE",
    "workflows.collection_followup": "FOLLOWUP",
    "people.scan": "PEOPLE", "assets.scope_prepare": "SCOPE_PREPARE",
    "assets.rendition_prepare": "RENDITION", "assets.selection_prepare": "FREEZE",
    "assets.member_selection_prepare": "FREEZE", "assets.organization_batch": "ORGANIZE",
    "collections.manual_members": "MEMBERS", "workflows.rebuild_visual": "ENCODE",
}
SOURCE_BUILD = "workflows.tags.source_set_build"
TAG_INDEX_KINDS = {SOURCE_BUILD, "workflows.tags.project"}
COUNTS = (
    ("previous_prepared", "续跑前已准备"), ("previous_scanned", "续跑前已检测"),
    ("gpu_images", "本轮 GPU 推理"), ("cpu_images", "本轮 CPU 推理"),
    ("resumed_prepared", "本轮复用原图"), ("resumed_detected", "本轮复用检测"),
    ("read_this_run", "本轮实读原图"), ("inferred_this_run", "本轮实际推理"),
    ("read_bytes_this_run", "本轮实读字节"), ("peak_input_staging_bytes", "本轮原图暂存峰值字节"),
    ("prepared", "已准备"), ("prepared_bytes", "已准备字节"), ("file_bytes", "当前文件已读字节"), ("scanned", "已检测"), ("selected", "已选择"),
    ("discovered", "已发现"), ("succeeded", "成功"), ("failed", "失败"), ("reused", "复用"),
    ("skipped", "跳过"), ("new", "新增"), ("faces", "人脸"), ("chunks", "已整理批次"),
    ("missing", "标记缺失"), ("tags_queued", "已安排标签预测"), ("people_queued", "已安排人脸扫描"),
    ("matched", "已切换"), ("unmatched", "保留本地"), ("external_skipped", "跳过外部缩略图"),
    ("converted", "已压缩"),
    ("imported_tags", "标签关联"), ("changed", "待核验"),
    ("imported_ratings", "digiKam 评分"), ("verified_aliases", "内容核验后关联"),
    ("imported_comments", "digiKam 说明与标题"),
    ("recorded_unreadable", "已有失败记录"), ("other_recorded", "其他已有登记"),
)
ACTIVE_LIMIT = 24
MODULES = {
    "library": "图库与入库", "tags": "标签与模型", "people": "人物",
    "assets": "图像与组织", "albums": "相册", "evaluation": "评测", "system": "系统与其他",
}
FILTERS = """
  CASE
    WHEN action in ('workflows.library_ingest','workflows.scoped_ingest','workflows.collection_followup','workflows.collection_remove','workflows.collection_missing_cleanup','assets.thumbnail_compaction') OR action LIKE 'collection%' OR action LIKE 'ingest%' OR action LIKE 'libraries.%' THEN 'library'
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
    if state == "AWAITING_REVIEW":
        phase = "等待发布审核"
    elif state == "PAUSED":
        phase = "标签扫描已暂停，等待恢复"
    elif state == "QUEUED":
        phase = "等待后台调度"
    elif state == "RUNNING":
        stage = data.get("stage")
        phase = STAGES.get(stage if isinstance(stage, str) else DEFAULT_STAGE.get(action), "正在处理")
    done, total = _count(data.get("processed")), _count(data.get("total"))
    if action == "assets.thumbnail_compaction":
        done = _count(data.get("checked"))
    if action == "assets.digikam_thumbnail_reuse" and state == "RUNNING":
        phase = "匹配已有图片并验证外部缩略图"
    if action == "people.scan":
        done, total = _count(data.get("scanned")), _count(people_total)
        if isinstance(data.get("stage"), str) and data["stage"].startswith("PEOPLE_"):
            total = max(0, data.get("selected", 0) - data.get("reused", 0))
            if data["stage"] == "PEOPLE_RESUME_SELECT":
                done = data.get("previous_prepared")
                total = data.get("selected", 0) - data.get("reused", 0)
            elif data["stage"] == "PEOPLE_SELECT":
                done = data.get("checked", 0)
            elif data["stage"] in {"PEOPLE_PREPARE", "PEOPLE_RESUME"}:
                done = max(data.get("prepared", 0), data.get("previous_prepared", 0))
            elif data["stage"] in {"PEOPLE_RESUME_DETECT", "PEOPLE_DETECT"}:
                done = max(data.get("scanned", 0), data.get("previous_scanned", 0))
            elif state == "RUNNING" and data["stage"] != "PEOPLE_DETECT":
                done = None
    elif action in {"workflows.library_ingest", "workflows.scoped_ingest"} and done is None:
        parts = [_count(data.get(name)) for name in ("succeeded", "failed", "skipped")]
        if any(part is not None for part in parts):
            done = sum(part or 0 for part in parts)
    if action == "workflows.tags.predict" and data.get("stage") == "BUILD":
        predicted = data.get("prediction_progress")
        if phase is not None and total:
            phase = f"{phase}（索引 {done or 0}/{total}）"
        if isinstance(predicted, dict):
            data = {**data, **predicted}
            done, total = _count(predicted.get("processed")), _count(predicted.get("total"))
        else:
            done, total = None, None
    if data.get("legacy_automatic_continued") and phase is not None:
        phase += " · 已接续旧自动任务"
    automatic_index = action == SOURCE_BUILD and "rebuilt_chunks_this_run" in data
    if automatic_index:
        done, total = None, None
        if state == "RUNNING" and data.get("stage") in {"BUILD", "VERIFY_INDEX"}:
            phase = ("校验本轮索引变化" if data["stage"] == "VERIFY_INDEX" else "按块更新标签搜索索引")
            if data["stage"] == "BUILD" and _count(data.get("total_chunks")):
                done, total = _count(data.get("chunks")), _count(data["total_chunks"])
    counts = [{"label": label, "value": value}
              for key, label in COUNTS
              if not (automatic_index and key == "chunks")
              if not (action == "assets.scope_prepare" and key == "reused")
              if (value := _count(data.get(key))) is not None and (value or key not in {"failed", "skipped"})]
    if action in {"workflows.scoped_ingest", "workflows.library_ingest"}:
        classified = 0
        for key, label in (("thumb_digikam", "复用 digiKam 缩略图"), ("thumb_cached", "复用 PVI 缓存"),
                           ("thumb_generated", "本次新生成缩略图")):
            if (value := _count(data.get(key))) is not None:
                counts.append({"label": label, "value": value})
                classified += value
        unclassified = (_count(data.get("succeeded")) or 0) - classified
        if unclassified > 0 or (action == "workflows.library_ingest" and "thumb_cached" in data):
            counts.append({"label": "此前成功项（无本次缩略图分类）", "value": unclassified})
    if action == "assets.scope_prepare":
        checked, skipped = _count(data.get("hashed")), _count(data.get("excluded"))
        if checked is not None and skipped is not None:
            done = checked + skipped
        for key, label in (("enumerated", "已发现"), ("hashed", "已核验"), ("excluded", "已跳过"),
                           ("reused", "复用哈希"), ("originals_read", "实读原图"), ("read_bytes", "实读字节")):
            if (value := _count(data.get(key))) is not None:
                counts.append({"label": label, "value": value})
    if source_batches and "chunks" not in data:
        counts.append({"label": "已整理批次", "value": source_batches})
    if action == SOURCE_BUILD:
        for key, label in (
            ("coverage_assets", "索引覆盖图片"),
            ("prediction_artifacts_checked", "本轮核验预测工件"),
            ("rebuilt_chunks_this_run", "本轮构建块"),
            ("certified_reused_chunks", "本轮复用已校验块"),
            ("directory_reused_chunks", "本轮未重新读取的索引块"),
            ("reused_source_rows", "重建块内复用的图片来源对"),
        ):
            if (value := _count(data.get(key))) is not None:
                counts.append({"label": label, "value": value})
    progress = None if done is None else {
        "done": done, "total": total if total and total >= done else None,
        "unit": "块" if automatic_index else "张" if action in TAG_INDEX_KINDS | {
            "people.scan", "workflows.tags.predict", "workflows.tags.legacy_import",
            "assets.digikam_thumbnail_reuse", "assets.thumbnail_compaction",
        } else "个文件" if action in {"assets.scope_prepare", "workflows.scoped_ingest"} else "项",
    }
    outcome = None
    if (action == "assets.thumbnail_compaction" and state == "SUCCEEDED"
            and done == 0 and _count(data.get("external_skipped"))):
        outcome = "已排除 digiKam 缩略图，本批无需压缩。"
    if action in TAG_INDEX_KINDS:
        if data.get("search_updated") is True and state == "SUCCEEDED":
            outcome = "本次更新已发布，搜索可使用新索引。"
        elif state in {"QUEUED", "RUNNING"}:
            outcome = "发布完成后，新索引才会用于搜索。"
        scope_reason = data.get("index_scope_reason")
        reason = {
            "SMALL_SCOPE": "本轮范围较小，直接构建索引块。",
            "NO_VERIFIED_BASE": "本轮缺少可验证的旧索引，重新构建本次发布范围。",
            "NO_MATCHING_INPUT": "本轮输入、范围或规则发生变化，没有匹配的旧索引块。",
        }.get(scope_reason) if isinstance(scope_reason, str) else None
        if reason:
            outcome = f"{outcome} {reason}" if outcome else reason
    elif action in {"workflows.tags.predict", "workflows.tags.legacy_import"} and state in {"SUCCEEDED", "PARTIAL"}:
        outcome = ("本次任务已更新标签搜索索引。" if data.get("search_updated") is True
                   else "预测记录已处理，搜索结果以已发布的标签索引为准。")
        if "publication_target_revision" in data:
            outcome = "本批预测已保存。搜索进度见标签索引状态。"
    if action == "workflows.library_ingest" and data.get("succeeded") and "thumb_cached" not in data:
        outcome = "此次历史任务未记录复用 digiKam、复用 PVI 和新生成缩略图的数量。"
    if cleanup_index:
        outcome = ("已发布清理后的搜索索引。模型推理任务为 0。"
                   if state == "SUCCEEDED" else "仅更新搜索索引。模型推理任务为 0。")
    return {"phase": phase, "progress": progress, "counts": counts, "outcome": outcome}


def _prediction_batches(tx, rows):
    ids = list({r["entity_id"] for r in rows if r["action"] == "workflows.tags.predict"})
    if not ids:
        return {}
    # Drive exact child lookups from the page and the small set of parent operations.
    links = tx.connection.execute(text("""
        SELECT page.value AS child, parent.job_id AS operation_id,
               json_extract(parent.payload_json,'$.name') AS collection,
               json_extract(parent.checkpoint_json,'$.names') AS names,
               json_extract(link.details_json,'$.source_id') AS source_id,
               json_extract(link.details_json,'$.dispatched') AS images,
               json_extract(link.details_json,'$.run_id') AS run_id,
               json_extract(run.manifest_json,'$.manual_missing.target.device') AS device
        FROM json_each(:ids) page CROSS JOIN jobs parent CROSS JOIN job_items link
        LEFT JOIN tag_prediction_runs run ON run.run_id=json_extract(link.details_json,'$.run_id')
        WHERE parent.kind='workflows.tags.collection_complete'
          AND link.job_id=parent.job_id AND link.item_key='child:'||page.value
    """), {"ids": json.dumps(ids)})
    return {r.child: dict(operation_id=r.operation_id, collection=r.collection, run_id=r.run_id,
                          model=_checkpoint(r.names).get(r.source_id), images=r.images, device=r.device)
            for r in links}


def register_system_logs(app, container, mutate):
    def failed_ingest(tx, identity):
        job = container.jobs.get(tx, str(identity))
        require(job["kind"] == "workflows.library_ingest" and job["library_id"]
                and job["state"] in {"FAILED", "PARTIAL", "CANCELLED"},
                "INGEST_FAILURES_UNAVAILABLE", "此任务没有可查看的入库失败明细。", 404)
        return job

    @app.get("/api/system/logs/jobs/{identity}/formats")
    def ingest_formats(identity: UUID):
        with container.store.read() as tx:
            job = container.jobs.get(tx, str(identity))
            require(job["kind"] == "workflows.library_ingest", "INGEST_FORMATS_UNAVAILABLE", status=404)
            counts = Counter()
            for key, path in tx.connection.execute(text("""
                SELECT item_key,json_extract(details_json,'$.path') FROM job_items
                WHERE job_id=:job AND state='SKIPPED' AND error_code='UNSUPPORTED_FORMAT'
            """), {"job": str(identity)}):
                name = key[9:] if key.startswith("SCANPATH:") else path
                suffix = (PureWindowsPath(name).suffix.lower() or "无扩展名") if name else "历史路径未记录"
                counts[suffix] += 1
        return {"skipped": dict(counts.most_common()), "supported": sorted(EXTENSIONS)}

    @app.get("/api/system/logs/jobs/{identity}/failures")
    def ingest_failures(identity: UUID, group: FailureGroup, after: str = Query("", max_length=32768),
                        limit: int = Query(50, ge=1, le=100)):
        with container.store.read() as tx:
            job = failed_ingest(tx, identity)
            root = container.assets.library(tx, job["library_id"])["root"]
            page = list_failures(container, tx, job, root, group, after, limit)
            checkpoint = job.get("checkpoint") or {}
            if (job["payload"].get("scan_path_keys") and "total" in checkpoint
                    and checkpoint.get("processed") == checkpoint["total"]):
                page["retry_operation"] = tx.connection.exec_driver_sql(
                    "SELECT operation_id FROM collection_lifecycle WHERE library_id=? "
                    "AND json_extract(result_json,'$.job_id')=? LIMIT 1",
                    (job["library_id"], str(identity)),
                ).scalar()
            for item in page["items"]:
                item["message"] = failure_message(item, REASONS.get(item["code"], "请查看错误码。"))
            return page

    @app.get("/api/system/logs/jobs/{identity}/failure-file")
    def ingest_failure_file(identity: UUID, key: str = Query(..., min_length=1, max_length=32768)):
        with container.store.read() as tx:
            return failure_file(container, tx, failed_ingest(tx, identity), key)

    @app.post("/api/system/logs/jobs/{identity}/retry-tags")
    def retry_tags(identity: UUID, request: Request):
        return mutate(request, lambda tx: (202, retry_tag_followup(container, tx, str(identity))))

    @app.post("/api/system/background/{action}")
    def background(action: Literal["pause", "resume"], request: Request):
        def change(tx):
            container.jobs.set_background_paused(tx, action == "pause")
            return 200, {"paused": action == "pause"}
        return mutate(request, change)

    @app.get("/api/system/activity")
    def activity():
        with container.store.read() as tx:
            db = tx.connection
            next_ready = container.jobs.next_ready(tx)
            held = container.jobs.background_paused(tx)
            # Read all in-flight rows before hiding children or limiting the visible list.
            running = set(db.exec_driver_sql("SELECT job_id FROM jobs WHERE state='RUNNING'").scalars())
            child_updates = {}
            if running:
                child_updates = dict(db.exec_driver_sql("""
                    SELECT parent.job_id,max(child.updated_at)
                    FROM jobs parent JOIN json_each(parent.checkpoint_json,'$.waiting_job_ids') dependency
                    JOIN jobs child ON child.job_id=dependency.value AND child.state='RUNNING'
                    WHERE parent.kind='workflows.tags.collection_complete' AND parent.state IN ('QUEUED','RUNNING')
                    GROUP BY parent.job_id
                """).all())
            inflight = running | child_updates.keys()
            permit = paused_permit.current(tx, container.store.epoch(tx)) if held else None
            permitted = set(paused_permit.eligible(container.jobs, tx, permit)) if permit else set()
            params = {"held": held, "executing": json.dumps(sorted(inflight | permitted))}
            totals = {row.state: row.amount for row in db.execute(text(f"""
                SELECT {ACTIVITY_STATE} AS state,
                       COUNT(*) AS amount
                FROM jobs j LEFT JOIN app_state h ON h.name='tag-scan-held:'||j.job_id
                WHERE j.state IN ('QUEUED','RUNNING') AND {VISIBLE_ACTIVITY} GROUP BY 1
            """), params)}
            rows = db.execute(text(f"""
                WITH selected AS (
                    SELECT j.job_id,j.kind,{QUEUE_PRIORITY} AS priority,
                           {ACTIVITY_STATE} AS live_state,
                           j.created_at,j.updated_at,j.checkpoint_json,json_extract(j.payload_json,'$.batch_id') AS batch_id,
                           COALESCE(j.library_id,json_extract(j.payload_json,'$.library_id'),
                                    json_extract(j.payload_json,'$.auto_library_id')) AS library_id,
                           json_type(j.payload_json,'$.changes')='object' AS automatic_sync,
                           json_extract(j.payload_json,'$.purpose')='collection_tag_cleanup' AS cleanup_index,
                           CASE WHEN j.kind='people.scan' AND json_valid(j.payload_json)
                                THEN json_array_length(j.payload_json,'$.assets') END AS people_total
                    FROM jobs j LEFT JOIN app_state h ON h.name='tag-scan-held:'||j.job_id
                    WHERE j.state IN ('QUEUED','RUNNING') AND {VISIBLE_ACTIVITY}
                    ORDER BY j.job_id IN (SELECT value FROM json_each(:executing)) DESC, j.state='RUNNING' DESC, h.name IS NOT NULL,
                             j.job_id IS :next_ready DESC, priority, j.created_at,j.job_id LIMIT :limit
                )
                SELECT s.*, l.display_name AS collection, m.tagger_id AS model,
                       l.root AS source_root, prep.selection_json AS source_selection,
                       json_extract(prepared.checkpoint_json,'$.hashed') AS scope_total,
                       CASE WHEN s.kind IN ('workflows.tags.source_set_build','workflows.tags.predict') THEN
                           (SELECT MAX(p.count) FROM tag_source_builds b JOIN tag_source_progress p USING(build_id)
                            WHERE b.job_id=s.job_id)
                       END AS source_batches
                FROM selected s LEFT JOIN libraries l USING(library_id)
                LEFT JOIN ingest_batches batch ON s.kind='workflows.scoped_ingest' AND batch.batch_id=s.batch_id
                LEFT JOIN ingest_preparations prep ON prep.preparation_id=batch.preparation_id
                LEFT JOIN jobs prepared ON prepared.job_id=prep.job_id
                LEFT JOIN tag_prediction_runs r ON s.kind='workflows.tags.predict'
                    AND r.run_id=(SELECT json_extract(payload_json,'$.run_id') FROM jobs WHERE job_id=s.job_id)
                LEFT JOIN tag_prediction_profiles p USING(profile_id)
                LEFT JOIN tagger_manifests m USING(fingerprint)
                ORDER BY s.live_state='RUNNING' DESC, s.live_state='PAUSED',
                         s.job_id IS :next_ready DESC, s.priority, s.created_at,s.job_id
            """), {**params, "limit": ACTIVE_LIMIT, "next_ready": next_ready}).mappings().all()
            head = db.execute(text("""
                SELECT p.projection_id,p.created_at,p.prediction_revision,
                       json_extract(p.data_json,'$.coverage.any_source_ready') AS searchable_assets
                FROM tag_projections p
                WHERE p.projection_id=COALESCE(
                    (SELECT projection_id FROM tag_source_active WHERE singleton=1),
                    (SELECT projection_id FROM tag_active WHERE singleton=1))
            """)).first()
            pending = read_pending(tx)
            pending_index = None
            if (pending and matches_pointer(pending, container.tags.sources.pointer(tx))
                    and (head is None or head.prediction_revision < pending["revision"])):
                last = pending.get("publication_job_id")
                last_state = db.execute(text("SELECT state FROM jobs WHERE job_id=:id"), {"id": last}).scalar()
                pending_index = {
                    "changes": pending["count"],
                    "state": last_state if last_state in {"QUEUED", "RUNNING", "FAILED", "CANCELLED"} else "WAITING",
                }
                if (asset_count := pending_asset_count(tx, pending)) is not None:
                    pending_index["assets"] = asset_count
            progress_by_job = {
                row["job_id"]: collection_progress(db, row["job_id"], _checkpoint(row["checkpoint_json"]),
                                                   row["created_at"], row["live_state"]) for row in rows
                if row["kind"] == "workflows.tags.collection_complete"
            }
        people_scan = next((row for row in rows if row["live_state"] == "RUNNING"
                            and row["kind"] == "people.scan"), None)
        items = [{
            "id": row["job_id"], "action": row["kind"],
            "in_flight": row["job_id"] in inflight, "permitted": row["job_id"] in permitted,
            "operation_phase": _checkpoint(row["checkpoint_json"]).get("phase"),
            "title": ("清理标签后的索引更新" if row["cleanup_index"] else
                      "自动同步合集" if row["automatic_sync"] else ACTIONS.get(row["kind"], "后台任务")),
            "state": row["live_state"],
            "library_id": row["library_id"], "status": STATES[row["live_state"]], "collection": row["collection"], "model": row["model"],
            "created_at": row["created_at"], "updated_at": max(row["updated_at"], child_updates.get(row["job_id"], "")),
            "next_ready": row["live_state"] == "QUEUED" and row["job_id"] == next_ready,
            "queue_reason": (
                None if row["live_state"] != "QUEUED"
                else "人物扫描正在运行，入库将在后台执行通道空出后领取"
                if people_scan is not None and row["kind"] in {"workflows.scoped_ingest", "workflows.library_ingest"}
                else "自动发布优先，让已保存的标签尽快可搜" if row["priority"] == -1
                else THUMBNAIL_QUEUE_NOTES.get(row["kind"])
            ),
            **_work_summary(row["kind"], row["live_state"], _checkpoint(row["checkpoint_json"]),
                            source_batches=row["source_batches"], people_total=row["people_total"],
                            cleanup_index=row["cleanup_index"]),
        } for row in rows]
        for item, row in zip(items, rows):
            if row["kind"] == "workflows.tags.collection_complete":
                summary = progress_by_job[row["job_id"]]
                item["counts"] = summary["counts"]
                item["throughput"] = summary["phase"]
                item["overview"] = summary["overview"]
                if row["live_state"] == "RUNNING" and summary["overview"]["stage"]:
                    item["phase"] = summary["overview"]["stage"]
                if summary["overview"].get("preparing"):
                    item["phase"] = "正在准备阶段审核，等待在途预测结算"
            if row["kind"] == "workflows.scoped_ingest":
                item["source_root"] = row["source_root"]
                item["scope_selection"] = _checkpoint(row["source_selection"]).get("include", [])
                if item["progress"] is None and row["scope_total"] is not None:
                    item["progress"] = {"done": 0, "total": row["scope_total"], "unit": "个文件"}
        return {"background_paused": held, "in_flight": len(running), "selective": bool(permitted),
                "items": items, "totals": totals, "worker_online": container.store.worker_online(),
                "tag_index": {
                    "published_at": head.created_at if head else None,
                    "projection_id": head.projection_id if head else None,
                    "prediction_revision": head.prediction_revision if head else None,
                    "searchable_assets": _count(head.searchable_assets) if head else None,
                    "pending": pending_index,
                }}

    @app.get("/api/system/logs")
    def logs(
        module: Literal["all", "library", "tags", "people", "assets", "albums", "evaluation", "system"] = "all",
        level: Literal["all", "INFO", "WARNING", "ERROR", "RESOLVED"] = "all",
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
                           CASE WHEN kind IN (:cleanup,'tags.collection_cleanup','jobs.paused_permit','jobs.paused_claim') THEN data_json END AS cleanup,
                           CASE WHEN kind IN (:cleanup,'tags.collection_cleanup')
                                     AND json_extract(data_json,'$.state')='PARTIAL' THEN 'WARNING'
                                WHEN kind='worker.state' AND json_extract(data_json,'$.state')='FAILED' THEN 'ERROR'
                                WHEN kind='worker.state' AND json_extract(data_json,'$.code')='SUPERSEDED' THEN 'INFO'
                                WHEN kind='worker.state' AND json_extract(data_json,'$.state') IN ('PARTIAL','CANCELLED') THEN 'WARNING'
                                ELSE 'INFO' END AS severity
                    FROM audit_events WHERE local_user_id=:user AND NOT (kind='worker.state'
                        AND coalesce(json_extract(data_json,'$.kind'),'')='workflows.tags.collection_complete')
                    UNION ALL
                    SELECT created_at,'o:'||job_id,kind,job_id,state,json_extract(error_json,'$.code'),NULL,
                        CASE WHEN state='FAILED' THEN 'ERROR' WHEN state IN ('PARTIAL','CANCELLED') THEN 'WARNING' ELSE 'INFO' END
                        FROM jobs WHERE kind='workflows.tags.collection_complete'
                    UNION ALL
                    SELECT created_at,'q:'||job_id,kind,job_id,'QUEUED',NULL,NULL,'INFO' FROM jobs WHERE kind!='workflows.tags.collection_complete'
                    UNION ALL
                    SELECT updated_at,'j:'||j.job_id,kind,j.job_id,state,json_extract(error_json,'$.code'),NULL,
                           CASE WHEN state='FAILED' THEN 'ERROR'
                                WHEN json_extract(error_json,'$.code')='SUPERSEDED' THEN 'INFO'
                                WHEN state IN ('PARTIAL','CANCELLED') THEN 'WARNING' ELSE 'INFO' END
                    FROM jobs j WHERE state!='QUEUED' AND kind!='workflows.tags.collection_complete' AND NOT EXISTS(
                        SELECT 1 FROM audit_events a WHERE a.entity_id=j.job_id AND a.kind='worker.state'
                    )
                ),
                classified AS (SELECT *, at||'|'||key AS cursor, """ + FILTERS + """ AS module FROM events),
                resolution AS (
                    SELECT *, CASE WHEN action='workflows.library_ingest' AND status IN ('FAILED','PARTIAL')
                       AND (status='PARTIAL' OR error_code IS NULL)
                       AND EXISTS (SELECT 1 FROM job_items i WHERE i.job_id=entity_id
                                   AND i.state IN ('FAILED','SKIPPED'))
                       AND NOT EXISTS (SELECT 1 FROM job_items i WHERE i.job_id=entity_id
                                   AND i.state IN ('FAILED','SKIPPED')
                                   AND NOT """ + EXPECTED_IMPORT_SKIP + """
                                   AND """ + UNRESOLVED_IMPORT_ITEM + """)
                       THEN 1 ELSE 0 END AS resolved FROM classified
                )
                SELECT * FROM resolution
                WHERE (:module='all' OR module=:module)
                  AND (:level='all' OR (:level='RESOLVED' AND resolved)
                       OR severity=:level)
                  AND (:before IS NULL OR cursor<:before)
                  AND (:keyword='' OR instr(lower(coalesce(action,'')),:keyword)>0
                       OR instr(lower(coalesce(entity_id,'')),:keyword)>0
                       OR (action='workflows.tags.collection_complete' AND EXISTS (
                           SELECT 1 FROM jobs op WHERE op.job_id=entity_id AND
                           instr(lower(json_extract(op.payload_json,'$.name')||' · 精准补扫标签'),:keyword)>0))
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
                SELECT j.job_id,j.state,j.checkpoint_json,j.error_json,l.display_name AS collection,
                       CASE WHEN j.state='RUNNING' THEN (
                           SELECT 'a:'||printf('%020d',a.event_seq) FROM audit_events a
                           WHERE a.entity_id=j.job_id AND a.local_user_id=:user AND a.kind='worker.state'
                             AND json_extract(a.data_json,'$.state')='RUNNING'
                           ORDER BY a.event_seq DESC LIMIT 1
                       ) END AS running_event,
                       CASE WHEN j.kind='people.scan' AND json_valid(j.payload_json)
                            THEN json_array_length(j.payload_json,'$.assets') END AS people_total,
                       CASE WHEN j.kind IN ('workflows.tags.source_set_build','workflows.tags.predict') THEN
                           (SELECT MAX(p.count) FROM tag_source_builds b JOIN tag_source_progress p USING(build_id)
                            WHERE b.job_id=j.job_id)
                       END AS source_batches,
                       CASE WHEN j.kind=:followup THEN
                           (SELECT child.job_id FROM jobs child WHERE child.retry_of=j.job_id AND child.kind=:followup
                            ORDER BY child.rowid DESC LIMIT 1)
                       END AS tag_retry_job,
                       json_extract(j.payload_json,'$.auto_tags') AS auto_tags,
                       json_type(j.payload_json,'$.changes')='object' AS automatic_sync,
                       json_extract(j.payload_json,'$.purpose')='collection_tag_cleanup' AS cleanup_index
                FROM jobs j LEFT JOIN libraries l ON l.library_id=COALESCE(
                    j.library_id,json_extract(j.payload_json,'$.library_id'),json_extract(j.payload_json,'$.auto_library_id'))
                WHERE j.job_id IN (SELECT value FROM json_each(:ids))
            """), {"ids": job_ids, "followup": COLLECTION_FOLLOWUP,
                   "user": container.store.local_user(tx)})}
            batches = _prediction_batches(tx, rows[:limit])
            items = []
            for r in rows[:limit]:
                errors = []
                ingress = {}
                if r["status"] in {"FAILED", "PARTIAL"}:
                    ingest = r["action"] == "workflows.library_ingest"
                    unresolved = ("0" if r["resolved"] else
                                  "CASE WHEN " + UNRESOLVED_IMPORT_ITEM + " THEN 1 ELSE 0 END" if ingest else "1")
                    failures = tx.connection.execute(text(
                        "SELECT coalesce(error_code,'TASK_FAILED'),count(*),sum(" + unresolved + ") "
                        "FROM job_items i WHERE job_id=:id AND state='FAILED' "
                        "GROUP BY error_code ORDER BY 3 DESC, 2 DESC"
                    ), {"id": r["entity_id"]}).all()
                    errors = [{"code": code, "count": active, "message": REASONS.get(code, "请查看关联任务和错误码。")}
                              for code, _, active in failures[:8] if active]
                    if failures and ingest:
                        original = {code: count for code, count, _ in failures}
                        ingress["ingest_failures"] = {"total": sum(original.values()), "groups": failure_groups(original)}
                if not errors and r["error_code"] and not r["resolved"]:
                    code = r["error_code"]
                    errors = [{"code": code, "message": REASONS.get(code, "请查看关联任务和错误码。")}]
                job = jobs.get(r["entity_id"])
                batch = batches.get(r["entity_id"]) if r["action"] == "workflows.tags.predict" else None
                if batch:
                    ingress["prediction_batch"] = batch
                if job and r["action"] == "workflows.tags.predict" and r["status"] == job.state:
                    error = _checkpoint(job.error_json)
                    if error.get("code") == "MANUAL_REPLAN_REQUIRED":
                        reason = error.get("gpu_reason")
                        stage = {"LOAD": "加载模型", "INFERENCE": "运行推理"}.get(error.get("gpu_stage"))
                        if reason in {"MODEL_GPU_UNAVAILABLE", "MODEL_GPU_PRESSURE", "PREDICTOR_RESOURCE_EXHAUSTED"}:
                            message = REASONS[reason]
                            budget = error.get("gpu_budget") or {}
                            if reason == "MODEL_GPU_PRESSURE" and all(
                                _count(budget.get(k)) is not None for k in ("free_mib", "used_mib", "reserve_mib")
                            ):
                                message = (f"显卡余量未通过检查。已用 {budget['used_mib']} MiB，"
                                           f"空闲 {budget['free_mib']} MiB，需预留 {budget['reserve_mib']} MiB。")
                            errors.insert(0, {"code": reason, "message": (stage + "时，" if stage else "") + message})
                        if not any(e["code"] == error["code"] for e in errors):
                            errors.append({"code": error["code"], "message": REASONS[error["code"]]})
                        if not reason:
                            timing = _checkpoint(job.checkpoint_json).get("attempt_timings") or {}
                            if "input_ms" in timing and "model_loads" not in timing:
                                errors[-1]["message"] += "已读取输入，未记录模型加载。"
                            errors[-1]["message"] += "旧记录未保存具体 GPU 错误。"
                if job and r["action"] == "workflows.tags.collection_complete" and job.state in {"FAILED", "PARTIAL"}:
                    for code in _checkpoint(job.checkpoint_json).get("errors", []):
                        if code in REASONS and not any(e["code"] == code for e in errors):
                            errors.append({"code": code, "message": REASONS[code]})
                if job and r["action"] == "assets.scope_prepare" and r["error_code"] == "SCOPE_LIMIT_EXCEEDED":
                    message = _checkpoint(job.error_json).get("message")
                    if not message or message == "自动标签输入或状态不符合要求":
                        message = "扫描范围超限。此历史任务未记录触发的具体上限。"
                    errors = [{"code": r["error_code"], "message": message}]
                if job and r["action"] == COLLECTION_FOLLOWUP and r["status"] == job.state:
                    error = _checkpoint(job.error_json)
                    if job.state in {"FAILED", "PARTIAL"} and job.auto_tags and tag_preflight_failed(error):
                        ingress["tag_preflight"] = {
                            "model": error.get("model_name") or error.get("model_fingerprint"),
                            "timed_out": (error.get("reason_code") == "MODEL_CHECK_TIMEOUT"
                                          or error.get("message") == "模型环境检查超时，请重试。"),
                            "retry_job_id": job.tag_retry_job,
                        }
                action = ACTIONS.get(r["action"], "后台任务" if job else MODULES[r["module"]] + "操作")
                if job and job.cleanup_index:
                    action = "清理标签后的索引更新"
                elif job and job.automatic_sync:
                    action = "自动同步合集"
                status = ("后来已入库" if r["resolved"] else
                          "已被替代" if r["error_code"] == "SUPERSEDED" else STATES.get(r["status"]))
                title = f"{action} · {status}" if status else action
                if job and r["action"]=="workflows.tags.collection_complete":
                    title=f"{job.collection} · 精准补扫标签"
                live = (job and job.state == r["status"] == "RUNNING"
                        and r["key"] == (job.running_event or "j:" + job.job_id))
                work = _work_summary(r["action"], r["status"], _checkpoint(job.checkpoint_json),
                                     people_total=job.people_total, source_batches=job.source_batches,
                                     cleanup_index=job.cleanup_index) if (
                    live or (job and ((r["status"] == job.state
                                       and job.state in {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"})
                                      or job.cleanup_index))
                ) else {}
                if live:
                    work["state"] = "RUNNING"
                if r["action"] == "workflows.library_ingest" and r["status"] in {"FAILED", "PARTIAL"}:
                    remaining = import_issue_counts(tx, r["entity_id"])
                    if r["resolved"]:
                        work["outcome"] = " ".join(filter(None, (work.get("outcome"), "原异常项已解决。")))
                    if work or remaining["resolved"]:
                        counts = [value for value in work.get("counts", [])
                                  if value["label"] not in {"失败", "跳过"}]
                        if remaining["resolved"] and "ingest_failures" in ingress:
                            counts.append({"label": "原扫描失败", "value": ingress["ingest_failures"]["total"]})
                        for key, label in (("failed", "未解决失败"), ("skipped", "未解决跳过"),
                                           ("resolved", "已解决"), ("ignored", "已跳过（非导入格式）")):
                            if remaining[key]:
                                counts.append({"label": label, "value": remaining[key]})
                        retry_scope = (container.jobs.retry_scope(tx, container.jobs.get(tx, r["entity_id"]))
                                       if not r["resolved"] and keyword and r["entity_id"].startswith(keyword) else None)
                        if r["resolved"]:
                            counts.append({"label": "当前可重试", "value": 0})
                        elif retry_scope is not None:
                            counts.append({"label": "当前可重试", "value": len(retry_scope["keys"])})
                            counts.extend({"label": label, "value": n} for label,n in retry_scope["blocked"].items())
                        work["counts"] = counts
                    if remaining["resolved"]:
                        ingress["import_resolution"] = (
                            "RESOLVED" if r["resolved"] else "PARTIALLY_RESOLVED"
                        )
                cleanup = _checkpoint(r["cleanup"])
                collection = job.collection if job else cleanup.get("collection")
                if batch:
                    collection = batch["collection"] or collection
                if r["action"] in {"jobs.paused_permit","jobs.paused_claim"}:
                    labels={"tags":"精准补标签","publish":"已确认的发布","prepare_files":"文件清单准备","import_only":"仅入库"}
                    owner=cleanup.get("root",r["entity_id"])
                    work={"outcome":f"限时放行：{labels.get(cleanup.get('stage'),'指定阶段')}，归属 {owner}。其他后台任务保持暂停。"}
                elif r["action"] == "tags.collection_cleanup":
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
                items.append({"key": r["key"], "at": r["at"], "module": r["module"],
                              "level": r["severity"], "title": title, "status": r["status"],
                              "action": r["action"], "id": r["entity_id"], "errors": errors,
                              "collection": collection, **work, **ingress})
        return {"items": items, "modules": MODULES, "next": rows[limit-1]["cursor"] if len(rows)>limit else None}
