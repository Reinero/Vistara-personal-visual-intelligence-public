import { useRef } from "react";
import type { useConfirmedInitialization } from "./useConfirmedInitialization";
export function ConfirmedInitializationCard({
  controller: c,
  scope,
  chooseConfirmed,
  navigate,
}: {
  controller: ReturnType<typeof useConfirmedInitialization>;
  scope: string;
  chooseConfirmed: () => void;
  navigate: (route: string) => void;
}) {
  const statusFocus = useRef<HTMLParagraphElement>(null);
  const states: Record<string, string> = {
    NEEDS_PREPARATION: "尚未准备",
    READY_EMPTY: "已就绪，当前没有人工标签结果",
    READY_CONFIRMED: "仅人工标签已就绪",
    SOURCE_MANAGED: "已有模型来源",
    BUILD_BLOCKED: "其他索引任务正在进行",
    QUEUED: "等待工作进程",
    RUNNING: "正在准备",
    SUCCEEDED: "准备完成",
    FAILED: "准备失败",
    CANCELLED: "已取消",
    SUPERSEDED: "上下文已变化",
  };
  const scopes: Record<string, string> = {
    EFFECTIVE: "有效标签（含预测）",
    CONFIRMED: "仅已确认",
    PREDICTED: "仅模型判断",
  };
  const v = c.value;
  if (
    v?.mode !== "NO_ACTIVE_SOURCE" &&
    !c.error &&
    !c.lookupAvailable &&
    !c.unsupported &&
    !c.recovery?.result &&
    !c.recovery?.observed &&
    !v?.build
  )
    return null;
  return (
    <section className="panel" aria-label="人工标签索引初始化" tabIndex={-1}>
      <h3>人工标签索引</h3>
      <p ref={statusFocus} tabIndex={-1} role="status">
        {c.busy
          ? "正在处理初始化操作…"
          : c.reading
            ? "正在核对索引状态…"
            : "索引准备与相册保存是独立操作。"}
      </p>
      <p>
        准备仅人工确认标签的查询索引，不运行或激活模型，不修改原图。未保存的相册草稿不跨刷新保留。
      </p>
      {!c.enabled && (
        <p role="alert">
          标签模块已停用；已有任务可去任务中心读取或取消，重新启用后查证原请求。
        </p>
      )}
      {c.unsupported && (
        <p>当前服务未支持受控初始化，请使用匹配版本；不会降级提交。</p>
      )}
      {c.error && <p role="alert">{c.error}。原意图保留，请重读或查证。</p>}
      {c.notice && (
        <p role="status" tabIndex={-1}>
          {c.notice}
        </p>
      )}
      {v && (
        <p>
          状态：{states[v.status] || "请重读状态"}
          {v.build
            ? ` · ${states[v.build.state] || "请重读状态"} · 已处理${v.build.checkpoint.processed ?? 0}${v.build.checkpoint.total === undefined ? "" : `/${v.build.checkpoint.total}`}张`
            : ""}
        </p>
      )}
      {v?.build?.error && <p role="alert">{v.build.error.message}</p>}
      {c.foreign && <p role="alert">其他操作结果待确认，请先回原入口恢复。</p>}
      <div className="toolbar">
        <button disabled={c.busy || c.reading} onClick={() => void c.refresh()}>
          重读初始化状态
        </button>
        <button
          disabled={
            !v?.available_actions.prepare_confirmed.allowed ||
            c.locked ||
            c.foreign ||
            c.reading
          }
          onClick={() =>
            void Promise.resolve(c.prepare()).then(() =>
              statusFocus.current?.focus(),
            )
          }
        >
          准备仅人工标签索引
        </button>
        {c.lookupAvailable && (
          <>
            <button disabled={c.busy || !v} onClick={() => void c.resolve()}>
              检查准备结果
            </button>
            <button
              disabled={c.busy || !c.canRetry}
              onClick={() => void c.retryOriginal()}
            >
              按原请求重试
            </button>
          </>
        )}
        {v?.build && ["QUEUED", "RUNNING"].includes(v.build.state) && (
          <button
            disabled={c.locked || c.foreign}
            onClick={() => void c.cancel()}
          >
            取消索引准备
          </button>
        )}
        {(v?.build ||
          c.recovery?.result?.job_id ||
          c.recovery?.observed?.job_id) && (
          <button onClick={() => navigate("jobs")}>查看初始化任务</button>
        )}
        {v?.current && scope !== "CONFIRMED" && (
          <button disabled={c.locked} onClick={chooseConfirmed}>
            改为仅人工标签
          </button>
        )}
      </div>
      {v?.current && scope !== "CONFIRMED" && (
        <p>
          当前查询范围仍为{scopes[scope] || scope}
          ；切换只改变草稿范围，需重新预览确认。
        </p>
      )}
    </section>
  );
}
