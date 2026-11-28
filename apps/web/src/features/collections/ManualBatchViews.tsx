import type { ManualBatchController } from "./useManualBatchController";
import type { ManualWrites } from "./manualControllerTypes";
import { jobText, outcomeText } from "./manualTypes";
type Props = {
  controller: ManualBatchController;
  supported: boolean;
  enabled: boolean;
  writes: ManualWrites;
  go: (route: string) => void;
};
export function ManualBatchHistoryView({
  controller,
  supported,
  writes,
  go,
}: Omit<Props, "enabled">) {
  const {
    items: batchHistory,
    next: batchNext,
    busy: listBusy,
    error: historyError,
    load: list,
  } = controller.history;
  const batchView = true,
    batchId = null;
  return (
    <>
      {batchView && !batchId && (
        <div className="panel">
          <h3>成员批次历史</h3>
          <button disabled={listBusy || !supported} onClick={() => void list()}>
            刷新成员批次历史
          </button>
          {historyError && <p role="alert">{historyError}</p>}
          <ul>
            {batchHistory.map((b) => (
              <li key={b.batch_id}>
                <button
                  disabled={writes.locked}
                  onClick={() => go(`manual-member-batches/${b.batch_id}`)}
                >
                  {b.batch_id.slice(0, 8)} ·{" "}
                  {b.operation === "ADD" ? "添加" : "移除"} · {b.counts.total}项
                  · {jobText[b.state]}
                </button>
              </li>
            ))}
          </ul>
          {batchNext && (
            <button disabled={listBusy} onClick={() => void list(batchNext)}>
              更多成员批次
            </button>
          )}
        </div>
      )}
    </>
  );
}

export function ManualBatchView({
  controller,
  enabled,
  writes,
  go,
}: Omit<Props, "supported">) {
  const {
    batch,
    readable,
    reading,
    attempts,
    itemError,
    refresh: loadBatch,
    refreshResults: loadResults,
    control: batchControl,
  } = controller;
  const { items, next: itemNext, busy: itemBusy } = controller.results;
  return (
    <>
      {batch && (
        <div className="panel">
          <h3>成员批次 {batch.batch_id.slice(0, 8)}</h3>
          <p>
            {batch.operation === "ADD" ? "添加成员" : "移除成员"} ·{" "}
            {batch.cancel_requested &&
            ["QUEUED", "RUNNING"].includes(batch.state)
              ? "取消中，等待安全点"
              : jobText[batch.state] || batch.state}
          </p>
          <p>
            相册 {batch.album_id} · 原固定目标 {batch.counts.total} · 当前尝试{" "}
            {batch.latest_attempt_id}
          </p>
          <p>
            本次已处理 {batch.attempt_progress.processed}/
            {batch.attempt_progress.total} · 尝试 {batch.attempt_count} 次
          </p>
          <p>
            累计成功 {batch.counts.success} · 无变化 {batch.counts.no_change} ·
            资格跳过 {batch.counts.skipped} · 技术失败 {batch.counts.failed} ·
            未处理 {batch.counts.unprocessed}
          </p>
          {batch.error && (
            <p role="alert">
              {batch.error.code} · {batch.error.message}
            </p>
          )}
          <button
            disabled={writes.busy || reading}
            onClick={() => void loadBatch()}
          >
            刷新成员批次状态
          </button>
          <button
            disabled={
              writes.locked ||
              !readable ||
              !batch.available_actions.cancel.allowed
            }
            onClick={() => void batchControl("cancel")}
          >
            取消后续成员处理
          </button>
          <button
            disabled={
              writes.locked ||
              !enabled ||
              !readable ||
              !batch.available_actions.retry.allowed
            }
            onClick={() => void batchControl("retry")}
          >
            重试原剩余成员
          </button>
          <button
            disabled={writes.locked}
            onClick={() => go(`manual-albums/${batch.album_id}`)}
          >
            返回目标手动相册
          </button>
          <p>
            取消保留已完成成员变化；重试不重新添加已经成功但后来被移除的成员。本片没有成员批次撤销。
          </p>
          <details open>
            <summary>成员逐项结果（仅身份，不含图片或名称正文）</summary>
            <button disabled={itemBusy} onClick={() => void loadResults()}>
              刷新成员逐项结果
            </button>
            {itemBusy && <p>正在刷新已加载结果…</p>}
            {itemError && (
              <p role="alert">
                结果读取失败：{itemError}。旧列表不是最新结果。
              </p>
            )}
            <ul>
              {items.map((i) => (
                <li key={i.asset_id}>
                  #{i.ordinal + 1} · {i.asset_id} ·{" "}
                  {outcomeText[i.outcome] || i.outcome}
                  {i.reason_code ? ` · ${i.reason_code}` : ""}
                </li>
              ))}
            </ul>
            {itemNext && (
              <button
                disabled={itemBusy}
                onClick={() => void loadResults(itemNext)}
              >
                更多成员逐项结果
              </button>
            )}
          </details>
          <details>
            <summary>成员尝试历史</summary>
            <ul>
              {attempts.map((a) => (
                <li key={a.attempt_id}>
                  {a.attempt_id} · {jobText[a.job_state] || a.job_state} ·{" "}
                  {a.target_count}项
                </li>
              ))}
            </ul>
          </details>
        </div>
      )}
    </>
  );
}
