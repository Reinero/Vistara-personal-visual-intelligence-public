import { useEffect, useRef, useState } from "react";
import { APIError, Asset, request } from "../../shared/api";
import { recoveryAdvice } from "./recovery";
import { Page } from "./types";

type Failure = {
  item_key: string;
  asset_id?: string | null;
  state: string;
  error_code: string | null;
};
type FailureAsset = Asset & { files: { enabled: boolean; status: string }[] };

// Reads the exact job reported by the batch; all mutations remain batch-scoped.
export function SourceFailures({
  jobId,
  revision,
  onOpen,
}: {
  jobId: string;
  revision: string;
  onOpen: (asset: Asset) => void;
}) {
  const [opened, setOpened] = useState(false);
  const [rows, setRows] = useState<Failure[]>([]);
  const [next, setNext] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [openError, setOpenError] = useState("");
  const openTicket = useRef(0);
  const ticket = useRef(0);
  const context = useRef(jobId);
  context.current = jobId;
  async function openAsset(id: string) {
    const own = ++openTicket.current;
    setOpenError("");
    try {
      const asset = await request<FailureAsset>(`/api/assets/${id}`);
      if (own !== openTicket.current || context.current !== jobId) return;
      if (asset.hidden) {
        setOpenError(
          "该图片当前已隐藏，不能从失败记录打开。请在原管理入口处理可见状态。",
        );
      } else if (
        !asset.files.some((file) => file.enabled && file.status === "AVAILABLE")
      ) {
        setOpenError(
          "该图片当前没有可用副本。请检查原目录或修复路径后再打开。",
        );
      } else onOpen(asset);
    } catch (e) {
      if (own !== openTicket.current || context.current !== jobId) return;
      if (e instanceof APIError && e.code === "STALE_SESSION") return;
      setOpenError(
        `图片无法打开：${(e as Error).message}。请检查权限和图片可用状态。`,
      );
    }
  }
  async function load(cursor: string | null = null) {
    const own = ++ticket.current;
    setBusy(true);
    setError("");
    setOpenError("");
    try {
      const result = await request<Page<Failure>>(
        `/api/jobs/${jobId}/items?state=FAILED&state=SKIPPED&limit=30${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (own !== ticket.current || context.current !== jobId) return;
      setRows((previous) =>
        cursor ? [...previous, ...result.items] : result.items,
      );
      setNext(result.next_cursor);
    } catch (e) {
      if (own !== ticket.current || context.current !== jobId) return;
      setError((e as Error).message);
      setNext(null);
    } finally {
      if (own === ticket.current) setBusy(false);
    }
  }
  useEffect(() => {
    setRows([]);
    setNext(null);
    setError("");
    setBusy(false);
    if (opened) void load();
    return () => {
      ticket.current++;
      openTicket.current++;
    };
  }, [opened, jobId, revision]);
  return (
    <div className="source-failures">
      <button
        type="button"
        aria-expanded={opened}
        onClick={() => setOpened(!opened)}
      >
        {opened ? "收起失败项" : "查看失败项与原因"}
      </button>
      {opened && (
        <>
          <p>
            仅显示本来源当前任务的失败/跳过项。恢复请使用上方“重试本批未完成项”，成功项不会重新计算。
          </p>
          <button disabled={busy} onClick={() => void load()}>
            刷新来源失败项
          </button>
          {busy && <p role="status">正在读取来源失败项…</p>}
          {error && (
            <p role="alert">
              失败项读取失败：{error}。请刷新，旧记录不代表最新状态。
            </p>
          )}
          {openError && <p role="alert">{openError}</p>}
          {!busy && !error && !rows.length && (
            <p>
              没有逐项失败记录。任务可能在处理图片前停止，请查看上方来源错误。
            </p>
          )}
          <ul>
            {rows.map((row) => (
              <li key={row.item_key}>
                <span>
                  图片记录 {row.item_key} ·{" "}
                  {row.state === "SKIPPED" ? "已跳过" : "失败"}
                </span>{" "}
                <code>{row.error_code || "UNKNOWN"}</code>
                <p>{recoveryAdvice(row.error_code || "UNKNOWN")}</p>
                {row.asset_id && (
                  <button
                    data-asset-id={row.asset_id}
                    onClick={() => void openAsset(row.asset_id!)}
                  >
                    查看失败图片
                  </button>
                )}
              </li>
            ))}
          </ul>
          {next && (
            <button disabled={busy} onClick={() => void load(next)}>
              更多来源失败项
            </button>
          )}
        </>
      )}
    </div>
  );
}
