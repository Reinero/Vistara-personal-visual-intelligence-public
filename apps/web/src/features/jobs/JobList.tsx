import { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { Job, request } from "../../shared/api";
import { status } from "../../shared/labels";
type Props = {
  jobs: Job[];
  busy: boolean;
  onRefresh: () => void;
  onCancel: (id: string) => void;
  onRetry: (id: string) => void;
};
export function JobList({ jobs, busy, onRefresh, onCancel, onRetry }: Props) {
  return (
    <section>
      <div className="summary">
        <span>扫描、特征和索引的状态独立显示</span>
        <button onClick={onRefresh}>
          <RefreshCw />
          刷新
        </button>
      </div>
      {jobs.length === 0 ? (
        <div className="empty">暂无任务</div>
      ) : (
        jobs.map((j) => (
          <article className="job panel" data-job-id={j.job_id} key={j.job_id}>
            <div className="job-head">
              <h2>
                {(
                  {
                    "evaluation.annotation.prepare": "标注项目准备",
                    "workflows.tags.predict": "自动标签预测",
                    "workflows.tags.project": "标签投影构建",
                    "workflows.tags.legacy_import": "旧标签只读导入",
                    "evaluation.annotation.candidates": "近重复候选",
                    "workflows.annotation.rank": "固定候选排名",
                    "evaluation.annotation.report": "开发报告",
                    "workflows.retrieval.sealed":
                      "封存检索评测（在原计划恢复）",
                    "workflows.rebuild_visual": "视觉索引构建",
                    "workflows.library_ingest": "图库扫描",
                    "assets.scope_prepare": "固定范围预检",
                    "workflows.scoped_ingest": "固定范围入库",
                    "workflows.tags.source_set_build": "标签共同发布与检索准备",
                    "assets.selection_prepare": "固定选择快照",
                    "assets.rendition_prepare": "屏幕预览准备",
                    "assets.member_selection_prepare": "相册移除专用快照",
                    "collections.manual_members": "手动相册成员批次",
                    "assets.organization_batch": "批量收藏与备注",
                  } as Record<string, string>
                )[j.kind] || "后台任务"}
              </h2>
              <span
                className={`badge ${["FAILED", "PARTIAL"].includes(j.state) ? "warning" : ""}`}
              >
                {j.kind === "assets.rendition_prepare"
                  ? (
                      {
                        RUNNING: "生成预览中",
                        SUCCEEDED: "预览准备完成",
                      } as Record<string, string>
                    )[j.state] || status[j.state]
                  : j.kind === "assets.selection_prepare"
                    ? (
                        {
                          RUNNING: "准备中",
                          SUCCEEDED: "快照准备完成",
                        } as Record<string, string>
                      )[j.state] || status[j.state]
                    : j.kind === "workflows.retrieval.sealed"
                      ? (
                          {
                            RUNNING: "执行中",
                            SUCCEEDED: "执行完成",
                          } as Record<string, string>
                        )[j.state] || status[j.state]
                      : j.kind === "evaluation.annotation.prepare" &&
                          j.state === "SUCCEEDED"
                        ? "准备完成"
                        : status[j.state]}
              </span>
              <small>{j.job_id.slice(0, 8)}</small>
              <div className="spacer" />
              {j.available_actions.cancel.allowed && (
                <button
                  disabled={busy || j.cancel_requested}
                  onClick={() => onCancel(j.job_id)}
                >
                  {j.cancel_requested ? "正在取消" : "取消"}
                </button>
              )}
              {j.available_actions.retry.allowed && (
                <button disabled={busy} onClick={() => onRetry(j.job_id)}>
                  重试未完成项
                </button>
              )}
            </div>
            <div className="stages">
              {j.stages.map((s) => (
                <div key={s.name}>
                  <span>
                    {
                      {
                        SCAN: "扫描文件",
                        RENDITION: "生成屏幕预览",
                        ENCODE: "提取特征",
                        INDEX: "发布索引",
                        PREPARE: "核验图片与准备标注项",
                        CLUSTERS: "准备近重复候选",
                        RANK: "固定候选排名",
                        REPORT: "开发报告",
                        SEALED_EVALUATION: "封存评测",
                        VERIFY: "核验输入",
                        PREDICT: "预测标签",
                        IMPORT: "只读导入",
                        PUBLISH: "保存待发布结果",
                        PROJECTION: "构建与发布标签投影",
                        FREEZE: "冻结已入库目标",
                        ORGANIZE: "等待批量整理",
                        MEMBERS: "处理固定相册成员",
                        APPLY: "逐项保存收藏备注",
                        UNDO: "逐项撤销原变更",
                      }[s.name]
                    }
                  </span>
                  <strong>
                    {j.kind === "assets.rendition_prepare"
                      ? (
                          {
                            RUNNING: "生成预览中",
                            SUCCEEDED: "预览准备完成",
                          } as Record<string, string>
                        )[j.state] || status[j.state]
                      : j.kind === "assets.selection_prepare"
                        ? (
                            {
                              RUNNING: "准备中",
                              SUCCEEDED: "准备完成",
                            } as Record<string, string>
                          )[s.state] || status[s.state]
                        : status[s.state] || s.state}
                  </strong>
                </div>
              ))}
            </div>
            {[
              "collections.manual_members",
              "assets.member_selection_prepare",
            ].includes(j.kind) && (
              <p className="muted">
                请在对应手动相册或成员批次查看固定范围、进度与取消重试。移除快照本身不会修改成员。
              </p>
            )}
            {j.kind === "assets.organization_batch" && (
              <p className="muted">
                本任务由整理批次持有。请在“整理批次”查看固定范围、逐项结果与取消、重试、撤销；不通过通用任务控制改写范围。
              </p>
            )}
            {j.kind === "assets.rendition_prepare" ? (
              (
                { RUNNING: "生成预览中", SUCCEEDED: "预览准备完成" } as Record<
                  string,
                  string
                >
              )[j.state] || status[j.state]
            ) : j.kind === "assets.selection_prepare" ? (
              <p className="muted">
                固定选择准备 {j.checkpoint.processed || 0}/
                {j.checkpoint.total || 0}
                ；不执行整理。请在“浏览与整理”的固定选择历史中查看或取消。
              </p>
            ) : (
              <p className="muted">
                处理 {j.checkpoint.processed || 0} · 成功{" "}
                {j.checkpoint.succeeded || 0} · 失败 {j.checkpoint.failed || 0}{" "}
                · 跳过 {j.checkpoint.skipped || 0}
              </p>
            )}
            {j.error && (
              <p role="alert">
                {j.error.code} · {j.error.message}
              </p>
            )}
            {j.kind === "workflows.library_ingest" && (
              <details>
                <summary>失败与跳过项</summary>
                <JobItems
                  id={j.job_id}
                  revision={JSON.stringify(j.checkpoint)}
                />
              </details>
            )}
          </article>
        ))
      )}
    </section>
  );
}
function JobItems({ id, revision }: { id: string; revision: string }) {
  const [items, setItems] = useState<
    { state: string; error_code: string | null; item_key: string }[]
  >([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState("");
  async function load(after = "") {
    try {
      const result = await request<{
        items: typeof items;
        next_cursor: string | null;
      }>(
        `/api/jobs/${id}/items?state=FAILED&state=SKIPPED&cursor=${encodeURIComponent(after)}`,
      );
      setItems((old) => (after ? [...old, ...result.items] : result.items));
      setCursor(result.next_cursor);
      setError("");
    } catch {
      setError("暂时无法读取失败项，请刷新任务。");
    }
  }
  useEffect(() => {
    load();
  }, [id, revision]);
  return (
    <>
      <ul>
        {items.map((i) => (
          <li key={i.item_key}>
            {i.error_code} <small>{i.item_key.slice(0, 18)}</small>
          </li>
        ))}
      </ul>
      {error && <p role="alert">{error}</p>}
      {cursor && <button onClick={() => load(cursor)}>加载更多记录</button>}
    </>
  );
}
