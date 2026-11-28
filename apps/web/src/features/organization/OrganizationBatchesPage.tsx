import { useEffect, useRef, useState } from "react";
import { APIError, mutate, request, resolvePending } from "../../shared/api";
import { savedOperation } from "../../shared/savedOperation";
import {
  BATCH_BOX,
  BATCH_PATH,
  digest,
  pendingOrganizationBatch,
  restoreBatch,
  verifyBatchReceipt,
  type Recovery,
} from "./batchRecovery";
import type {
  AcceptBody,
  Attempt,
  Batch,
  BatchItem,
  Command,
  Counts,
  Phase,
  Selection,
} from "./batchTypes";

const stateNames: Record<string, string> = {
  QUEUED: "已排队，等待工作进程",
  RUNNING: "处理中",
  SUCCEEDED: "处理完成",
  PARTIAL: "部分完成",
  FAILED: "处理失败",
  CANCELLED: "已取消后续处理",
};
const outcomeNames: Record<string, string> = {
  SUCCESS: "已保存",
  NO_CHANGE: "无需变化",
  SKIPPED: "资格跳过",
  CONFLICT: "版本冲突",
  FAILED: "技术失败",
  UNPROCESSED: "尚未处理",
};
const operationNames: Record<Command["operation"], string> = {
  SET_FAVORITE: "修改收藏",
  REPLACE_NOTE: "替换备注",
  CLEAR_NOTE: "清空备注",
};
function actionName(batch: Batch) {
  return batch.operation === "SET_FAVORITE" &&
    typeof batch.favorite === "boolean"
    ? batch.favorite
      ? "设为收藏"
      : "取消收藏"
    : operationNames[batch.operation];
}
function CountSummary({
  counts,
  undo = false,
}: {
  counts: Counts;
  undo?: boolean;
}) {
  return (
    <p className="batch-counts">
      固定目标 {counts.total} · {undo ? "已撤销" : "已保存"} {counts.success} ·
      无变化 {counts.no_change} · 资格跳过 {counts.skipped} · 版本冲突{" "}
      {counts.conflict} · 技术失败 {counts.failed} · 未处理 {counts.unprocessed}
    </p>
  );
}

export function OrganizationBatchesPage({
  batchId,
  selectionId,
  enabled,
  navigate,
  guard,
  onError,
}: {
  batchId: string | null;
  selectionId: string | null;
  enabled: boolean;
  navigate: (route: string) => void;
  guard: (fn: (() => boolean) | null) => void;
  onError: (error: unknown) => void;
}) {
  const [selection, setSelection] = useState<Selection | null>(null),
    [batch, setBatch] = useState<Batch | null>(null);
  const [choice, setChoice] = useState("FAVORITE"),
    [note, setNote] = useState(""),
    [confirmed, setConfirmed] = useState(false);
  const [undoConfirmed, setUndoConfirmed] = useState(false),
    [dirty, setDirty] = useState(false);
  const [pending, setPending] = useState<Recovery | null>(restoreBatch),
    [reentry, setReentry] = useState("");
  const [busy, setBusy] = useState(false),
    [loading, setLoading] = useState(false),
    [readable, setReadable] = useState(false);
  const [error, setError] = useState(""),
    [message, setMessage] = useState("");
  const [items, setItems] = useState<BatchItem[]>([]),
    [next, setNext] = useState<string | null>(null);
  const [itemPhase, setItemPhase] = useState<Phase>("APPLY"),
    [itemsBusy, setItemsBusy] = useState(false),
    [itemsError, setItemsError] = useState("");
  const [attempts, setAttempts] = useState<Attempt[]>([]),
    [attemptsError, setAttemptsError] = useState(""),
    [attemptsBusy, setAttemptsBusy] = useState(false);
  const [history, setHistory] = useState<Batch[]>([]),
    [historyNext, setHistoryNext] = useState<string | null>(null),
    [historyBusy, setHistoryBusy] = useState(false),
    [historyError, setHistoryError] = useState("");
  const alive = useRef(true),
    lock = useRef(false),
    readSequence = useRef(0),
    itemSequence = useRef(0),
    historySequence = useRef(0),
    attemptSequence = useRef(0);
  const flight = useRef<{ id: string; ticket: number } | null>(null),
    rawBody = useRef<object | null>(null);
  const route = useRef({ batchId, selectionId });
  route.current = { batchId, selectionId };
  const current = useRef({ dirty, pending });
  current.current = { dirty, pending };
  const status = useRef<HTMLParagraphElement>(null);
  const resetRoute = useRef<string | null>(null);
  const itemContext = useRef<string | null>(null);
  const itemReadContext = useRef<string | null>(null);
  const itemFlight = useRef<{
    ticket: number;
    controller: AbortController;
  } | null>(null);
  const itemRefreshQueued = useRef(false);
  const refreshItems = useRef<() => void>(() => {});
  const loadedItems = useRef(items);
  loadedItems.current = items;
  const foreign =
    Boolean(sessionStorage.getItem("pvi.pending")) &&
    !pendingOrganizationBatch();
  const locked = busy || Boolean(pending) || foreign;
  const noteLength = Array.from(note).length;
  const command: Command =
    choice === "NOTE"
      ? { operation: "REPLACE_NOTE", favorite: null, note }
      : choice === "CLEAR"
        ? { operation: "CLEAR_NOTE", favorite: null, note: null }
        : {
            operation: "SET_FAVORITE",
            favorite: choice === "FAVORITE",
            note: null,
          };

  function canLeave() {
    if (lock.current || current.current.pending) {
      setMessage("请先查证本次批量修改，原请求会继续保留。");
      return false;
    }
    return (
      !current.current.dirty ||
      window.confirm("批量整理草稿尚未提交，离开会丢失正文。是否离开？")
    );
  }
  function go(path: string) {
    if (canLeave()) navigate(path);
  }
  function reportError(e: unknown) {
    // The page owns recoverable operation/read errors; do not leave a second,
    // stale global "unknown write" warning after its local recovery succeeds.
    if (e instanceof APIError && [401, 403].includes(e.status)) onError(e);
  }
  function fail(e: unknown) {
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setError(`${(e as APIError).code || "ERROR"} · ${(e as Error).message}`);
    reportError(e);
  }
  useEffect(() => {
    alive.current = true;
    guard(canLeave);
    const unload = (e: BeforeUnloadEvent) => {
      if (lock.current || current.current.pending || current.current.dirty)
        e.preventDefault();
    };
    window.addEventListener("beforeunload", unload);
    return () => {
      alive.current = false;
      readSequence.current++;
      itemSequence.current++;
      historySequence.current++;
      attemptSequence.current++;
      flight.current = null;
      itemFlight.current?.controller.abort();
      itemFlight.current = null;
      itemRefreshQueued.current = false;
      guard(null);
      window.removeEventListener("beforeunload", unload);
    };
  }, [guard]);
  useEffect(() => {
    setConfirmed(false);
  }, [choice, note]);

  async function loadBatch(id = batchId) {
    if (!id || flight.current?.id === id) return;
    const ticket = ++readSequence.current;
    flight.current = { id, ticket };
    setLoading(true);
    try {
      const value = await request<Batch>(`${BATCH_PATH}/${id}`);
      if (
        !alive.current ||
        ticket !== readSequence.current ||
        route.current.batchId !== id
      )
        return;
      if (value.batch_id !== id)
        throw new APIError(
          "BATCH_CONTEXT_MISMATCH",
          "读取结果不属于当前批次",
          409,
        );
      setBatch(value);
      setReadable(true);
      setError("");
      setMessage((old) =>
        old.startsWith("请求已登记，但当前状态读取失败")
          ? "请求已登记，当前状态已刷新；请按最新逐项结果判断完成情况。"
          : old,
      );
      return true;
    } catch (e) {
      if (alive.current && ticket === readSequence.current) {
        setReadable(false);
        fail(e);
      }
      return false;
    } finally {
      if (flight.current?.ticket === ticket) flight.current = null;
      if (alive.current && ticket === readSequence.current) setLoading(false);
    }
  }
  async function loadSelection(id = selectionId) {
    if (!id) return;
    const ticket = ++readSequence.current;
    setLoading(true);
    setReadable(false);
    try {
      const value = await request<Selection>(`/api/asset-selections/${id}`);
      if (
        !alive.current ||
        ticket !== readSequence.current ||
        route.current.selectionId !== id
      )
        return;
      if (value.selection_id !== id)
        throw new APIError(
          "SELECTION_CONTEXT_MISMATCH",
          "读取结果不属于原选择",
          409,
        );
      setSelection(value);
      setReadable(true);
      setConfirmed(false);
      setError("");
    } catch (e) {
      if (alive.current && ticket === readSequence.current) fail(e);
    } finally {
      if (alive.current && ticket === readSequence.current) setLoading(false);
    }
  }
  async function loadItems(cursor: string | null = null) {
    if (!batchId || !batch) return;
    if (itemFlight.current) {
      itemRefreshQueued.current = true;
      return;
    }
    const controller = new AbortController();
    const id = batchId,
      phase = itemPhase,
      revision = batch.revision,
      ticket = ++itemSequence.current;
    itemFlight.current = { ticket, controller };
    setItemsBusy(true);
    setItemsError("");
    try {
      type Page = {
        items: BatchItem[];
        next_cursor: string | null;
        batch_id: string;
        phase: Phase;
        revision: number;
      };
      const expectedCount = cursor ? 0 : loadedItems.current.length;
      const readPage = async (at: string | null): Promise<Page> => {
        const page = await request<Page>(
          `${BATCH_PATH}/${id}/items?phase=${phase}&limit=50${at ? `&cursor=${encodeURIComponent(at)}` : ""}`,
          { signal: controller.signal },
        );
        if (
          page.batch_id !== id ||
          page.phase !== phase ||
          page.revision !== revision
        )
          throw new APIError(
            "BATCH_CONTEXT_MISMATCH",
            "结果版本已变化，请刷新批次和逐项结果",
            409,
          );
        return page;
      };
      let value = await readPage(cursor);
      const collected = [...value.items];
      while (!cursor && value.next_cursor && collected.length < expectedCount) {
        if (
          !alive.current ||
          ticket !== itemSequence.current ||
          route.current.batchId !== id
        )
          return;
        value = await readPage(value.next_cursor);
        collected.push(...value.items);
      }
      if (
        !alive.current ||
        ticket !== itemSequence.current ||
        route.current.batchId !== id
      )
        return;
      if (cursor && itemRefreshQueued.current) return;
      setItems((old) => (cursor ? [...old, ...collected] : collected));
      setNext(value.next_cursor);
    } catch (e) {
      if (alive.current && ticket === itemSequence.current) {
        setItemsError((e as Error).message);
        reportError(e);
      }
    } finally {
      if (itemFlight.current?.ticket === ticket) {
        itemFlight.current = null;
        if (alive.current && itemRefreshQueued.current) {
          itemRefreshQueued.current = false;
          refreshItems.current();
        } else if (alive.current) setItemsBusy(false);
      }
    }
  }
  refreshItems.current = () => {
    void loadItems();
  };
  async function loadAttempts() {
    if (!batchId) return;
    const id = batchId,
      ticket = ++attemptSequence.current;
    setAttemptsBusy(true);
    setAttemptsError("");
    try {
      const value = await request<{ batch_id: string; items: Attempt[] }>(
        `${BATCH_PATH}/${id}/attempts`,
      );
      if (
        !alive.current ||
        ticket !== attemptSequence.current ||
        route.current.batchId !== id
      )
        return;
      if (value.batch_id !== id)
        throw new APIError(
          "BATCH_CONTEXT_MISMATCH",
          "尝试历史不属于原批次",
          409,
        );
      setAttempts(value.items);
    } catch (e) {
      if (alive.current && ticket === attemptSequence.current) {
        setAttemptsError((e as Error).message);
        reportError(e);
      }
    } finally {
      if (alive.current && ticket === attemptSequence.current)
        setAttemptsBusy(false);
    }
  }
  async function loadHistory(cursor: string | null = null) {
    const ticket = ++historySequence.current;
    setHistoryBusy(true);
    setHistoryError("");
    try {
      const value = await request<{
        items: Batch[];
        next_cursor: string | null;
      }>(
        `${BATCH_PATH}?limit=20${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (!alive.current || ticket !== historySequence.current) return;
      setHistory((old) => (cursor ? [...old, ...value.items] : value.items));
      setHistoryNext(value.next_cursor);
    } catch (e) {
      if (alive.current && ticket === historySequence.current) {
        setHistoryError((e as Error).message);
        if (e instanceof APIError && e.code === "CURSOR_STALE")
          setHistoryNext(null);
        reportError(e);
      }
    } finally {
      if (alive.current && ticket === historySequence.current)
        setHistoryBusy(false);
    }
  }
  useEffect(() => {
    const key = `${batchId || ""}:${selectionId || ""}`;
    if (resetRoute.current === key) {
      setReadable(false);
      if (enabled) {
        if (batchId) void loadBatch();
        else if (selectionId) void loadSelection();
        else void loadHistory();
      }
      return;
    }
    resetRoute.current = key;
    readSequence.current++;
    itemSequence.current++;
    attemptSequence.current++;
    flight.current = null;
    setSelection(null);
    setBatch(null);
    setItems([]);
    setAttempts([]);
    setNext(null);
    setReadable(false);
    setItemsBusy(false);
    setAttemptsBusy(false);
    setLoading(false);
    setItemsError("");
    setAttemptsError("");
    setUndoConfirmed(false);
    setDirty(false);
    setNote("");
    setConfirmed(false);
    setItemPhase("APPLY");
    if (enabled) {
      if (batchId) void loadBatch();
      else if (selectionId) void loadSelection();
      else void loadHistory();
    }
  }, [batchId, selectionId, enabled]);
  useEffect(() => {
    if (
      !batch ||
      !readable ||
      locked ||
      !["QUEUED", "RUNNING"].includes(batch.state)
    )
      return;
    const timer = setInterval(() => void loadBatch(), 1500);
    return () => clearInterval(timer);
  }, [batch?.state, batchId, locked, readable]);
  useEffect(() => {
    const context = `${batchId || ""}:${itemPhase}`;
    if (itemContext.current !== context) {
      itemContext.current = context;
      loadedItems.current = [];
      setItems([]);
      setNext(null);
    }
    const readContext = `${context}:${batch?.revision}:${batch?.latest_attempt_id}:${readable}`;
    if (itemReadContext.current !== readContext) {
      itemReadContext.current = readContext;
      itemSequence.current++;
      itemFlight.current?.controller.abort();
      itemFlight.current = null;
      itemRefreshQueued.current = false;
      setItemsBusy(false);
    }
    attemptSequence.current++;
    setUndoConfirmed(false);
    if (batch && readable) {
      void loadItems();
      void loadAttempts();
    }
  }, [
    batchId,
    batch?.revision,
    batch?.phase,
    batch?.latest_attempt_id,
    batch?.state,
    batch?.attempt_progress.processed,
    itemPhase,
    readable,
  ]);

  function acknowledge(value: Batch) {
    setPending(null);
    setDirty(false);
    current.current = { pending: null, dirty: false };
    setNote("");
    setReentry("");
    setUndoConfirmed(false);
    rawBody.current = null;
    setMessage(
      "请求已登记；逐项保存结果以批次进度为准。取消不会回滚已保存项。",
    );
    route.current = { batchId: value.batch_id, selectionId: null };
    setBatch(value);
    setReadable(false);
    navigate(`organization-batches/${value.batch_id}`);
  }
  async function write(path: string, body: object, recovery: Recovery) {
    if (lock.current || foreign) return;
    lock.current = true;
    setBusy(true);
    setError("");
    readSequence.current++;
    flight.current = null;
    if (!pendingOrganizationBatch()) rawBody.current = body;
    try {
      const result = await savedOperation<Batch, Recovery>({
        path,
        body,
        storageKey: BATCH_BOX,
        metadata: recovery,
        send: (target, payload) =>
          mutate<Batch>(target, payload, (value) =>
            verifyBatchReceipt(value, recovery),
          ),
        confirmed: acknowledge,
        refresh: async (value) => await loadBatch(value.batch_id),
      });
      if (!alive.current) return;
      if (result.state === "UNKNOWN") {
        setPending(result.metadata);
        setMessage("结果待确认。请查证或用原请求重试，不要重新创建批次。");
      } else if (result.state === "REJECTED") {
        setPending(null);
        setReadable(false);
        setMessage("本次请求未接受，草稿保留。请刷新最新版本再核对。");
      } else if (result.state === "REFRESH_FAILED")
        setMessage(
          "请求已登记，但当前状态读取失败。请刷新批次，不能当作未提交重做。",
        );
      if (result.state !== "SAVED") fail(result.error);
    } catch (e) {
      if (alive.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) {
        setBusy(false);
        status.current?.focus();
      }
    }
  }
  async function accept() {
    if (
      !selection?.snapshot_checksum ||
      !confirmed ||
      locked ||
      !readable ||
      noteLength > 4000 ||
      !selection.available_actions.execute.allowed
    )
      return;
    const body: AcceptBody = {
      batch_schema_version: 1,
      selection_id: selection.selection_id,
      snapshot_checksum: selection.snapshot_checksum,
      expected_selection_revision: selection.revision,
      command,
    };
    lock.current = true;
    setBusy(true);
    let checksum: string;
    try {
      checksum = await digest(command);
    } catch (e) {
      fail(e);
      return;
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
    if (!alive.current) return;
    await write(BATCH_PATH, body, {
      kind: "ACCEPT",
      path: BATCH_PATH,
      base: { ...body, command: { ...command, note: null } },
      commandChecksum: checksum,
      storeId: selection.context.store_id,
    });
  }
  async function control(action: "cancel" | "retry" | "undo") {
    if (
      !batch ||
      !readable ||
      locked ||
      !batch.available_actions[action].allowed ||
      (action === "undo" && !undoConfirmed)
    )
      return;
    const path = `${BATCH_PATH}/${batch.batch_id}/${action}`,
      body = {
        expected_revision: batch.revision,
        expected_attempt_id: batch.latest_attempt_id,
      };
    await write(path, body, {
      kind: "CONTROL",
      path,
      body,
      commandChecksum: batch.command_checksum,
      storeId: batch.store_id,
      phase: action === "undo" ? "UNDO" : batch.phase,
    });
  }
  async function resolve() {
    if (lock.current || !pending) return;
    lock.current = true;
    setBusy(true);
    setError("");
    readSequence.current++;
    itemSequence.current++;
    attemptSequence.current++;
    flight.current = null;
    const original = sessionStorage.getItem("pvi.pending"),
      recovery = pending;
    try {
      const value = (await resolvePending()) as {
        state: string;
        result?: Batch;
      };
      if (!alive.current) return;
      if (value.state === "FOUND" && value.result) {
        verifyBatchReceipt(value.result, recovery);
        sessionStorage.removeItem(BATCH_BOX);
        acknowledge(value.result);
        await loadBatch(value.result.batch_id);
      } else
        setMessage(
          "尚无回执不表示未提交。原目标和版本已保留；需按原正文同 key 重试。",
        );
    } catch (e) {
      if (original) sessionStorage.setItem("pvi.pending", original);
      if (alive.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) {
        setBusy(false);
        status.current?.focus();
      }
    }
  }
  async function retryUnknown() {
    if (!pending || pending.kind === "LOOKUP" || lock.current) return;
    const body =
      rawBody.current ||
      (pending.kind === "CONTROL"
        ? pending.body
        : {
            ...pending.base,
            command: {
              ...pending.base.command,
              note:
                pending.base.command.operation === "REPLACE_NOTE"
                  ? reentry
                  : null,
            },
          });
    await write(pending.path, body, pending);
  }
  return (
    <section aria-label="批量收藏与备注" className="panel organization-batches">
      <h2>批量收藏与备注</h2>
      <p>
        只修改应用中的收藏和备注，不移动或修改原图。每批绑定一个固定快照，按图片身份计数。
      </p>
      <p ref={status} role="status" tabIndex={-1}>
        {message}
      </p>
      {error && <p role="alert">{error}</p>}
      {!enabled && (
        <p role="alert">
          当前服务未开放批量整理；已知请求仍可查证，暂不能新建或控制批次。
        </p>
      )}
      {foreign && <p role="alert">其他页面存在待确认操作，请先恢复。</p>}
      <div className="toolbar">
        <button disabled={busy} onClick={() => go("browse")}>
          返回浏览与整理
        </button>
        <button
          disabled={busy || !enabled}
          onClick={() => go("organization-batches")}
        >
          查看整理批次历史
        </button>
      </div>
      {pending && (
        <div className="notice">
          <h3>批量整理请求待确认</h3>
          <button disabled={busy} onClick={() => void resolve()}>
            查证批量整理
          </button>
          {pending.kind === "ACCEPT" &&
            pending.base.command.operation === "REPLACE_NOTE" &&
            !rawBody.current && (
              <label>
                重填原批量备注
                <textarea
                  aria-label="重填原批量备注"
                  value={reentry}
                  disabled={busy}
                  onChange={(e) => setReentry(e.target.value)}
                />
                正文未存入浏览器；请与原输入完全一致，空字符串同样属于原输入。
              </label>
            )}
          {pending.kind !== "LOOKUP" ? (
            <button
              disabled={busy || !enabled || Array.from(reentry).length > 4000}
              onClick={() => void retryUnknown()}
            >
              重试原批量请求
            </button>
          ) : (
            <p>原恢复元数据缺失或损坏，仅保留原 key 查证，不重建新请求。</p>
          )}
        </div>
      )}
      {selectionId && (
        <div className="panel">
          <h3>确认固定范围与动作</h3>
          <button
            disabled={busy || loading || !enabled}
            onClick={() => void loadSelection()}
          >
            刷新原快照
          </button>
          {loading && <p>正在读取原快照…</p>}
          {selection && (
            <>
              <p>
                选择 {selection.selection_id} · 固定{" "}
                {selection.item_count ?? "待确认"} 张 · {selection.state}
              </p>
              {selection.usage ? (
                <p>
                  此快照已绑定整理批次，不能再次提交。
                  <button
                    disabled={locked}
                    onClick={() =>
                      go(
                        selection.usage!.owner === "collections.manual_members"
                          ? `manual-member-batches/${selection.usage!.batch_id}`
                          : `organization-batches/${selection.usage!.batch_id}`,
                      )
                    }
                  >
                    打开已接受批次
                  </button>
                </p>
              ) : (
                <>
                  {!selection.available_actions.execute.allowed && (
                    <p role="alert">
                      当前快照不可接受：
                      {selection.available_actions.execute.reason_code ||
                        selection.state}
                      。请返回选择页重新核对。
                    </p>
                  )}
                  <fieldset
                    disabled={
                      locked ||
                      !enabled ||
                      !readable ||
                      !selection.available_actions.execute.allowed
                    }
                  >
                    <label>
                      批量动作
                      <select
                        aria-label="批量动作"
                        value={choice}
                        onChange={(e) => {
                          setChoice(e.target.value);
                          setDirty(true);
                        }}
                      >
                        <option value="FAVORITE">设为收藏</option>
                        <option value="UNFAVORITE">取消收藏</option>
                        <option value="NOTE">替换备注</option>
                        <option value="CLEAR">清空备注</option>
                      </select>
                    </label>
                    {choice === "NOTE" && (
                      <label>
                        统一备注
                        <textarea
                          aria-label="统一备注"
                          value={note}
                          onChange={(e) => {
                            setNote(e.target.value);
                            setDirty(true);
                          }}
                        />
                        {noteLength}/4000
                        字符。原备注会被替换，不自动合并；空正文等效清空，建议使用“清空备注”。
                      </label>
                    )}
                    {choice === "CLEAR" && (
                      <p role="alert">
                        将清空这批图片的原备注，不自动合并。后续有修改的项目无法直接撤销。
                      </p>
                    )}
                    {noteLength > 4000 && (
                      <p role="alert">备注超过4000个字符，请缩短后再确认。</p>
                    )}
                    <p>
                      隐藏、文件资格变化或版本冲突会单列，不能保证每项都会修改；不会换副本或强行覆盖。
                    </p>
                    <label>
                      <input
                        type="checkbox"
                        checked={confirmed}
                        onChange={(e) => {
                          setConfirmed(e.target.checked);
                          setDirty(true);
                        }}
                      />
                      我已确认对固定 {selection.item_count} 张图片执行此动作
                      {choice === "NOTE" || choice === "CLEAR"
                        ? "，并理解原备注将被替换或清空"
                        : ""}
                    </label>
                    <button
                      className="primary"
                      disabled={!confirmed || noteLength > 4000}
                      onClick={() => void accept()}
                    >
                      提交批量整理
                    </button>
                  </fieldset>
                </>
              )}
            </>
          )}
        </div>
      )}
      {batchId && (
        <div className="panel">
          <h3>整理批次 {batchId.slice(0, 8)}</h3>
          <button
            disabled={busy || loading || !enabled}
            onClick={() => void loadBatch()}
          >
            刷新批次状态
          </button>
          {loading && <p>正在读取批次…</p>}
          {batch && (
            <>
              <p>
                {actionName(batch)} · 原范围 {batch.original_target_count} 张 ·{" "}
                {batch.phase === "UNDO" ? "撤销阶段" : "执行阶段"} ·{" "}
                {batch.cancel_requested &&
                ["QUEUED", "RUNNING"].includes(batch.state)
                  ? "取消中，等待安全点停止"
                  : stateNames[batch.state] || batch.state}
              </p>
              <p>
                批次 {batch.batch_id} · 当前尝试 {batch.latest_attempt_id} ·
                已尝试 {batch.attempt_count} 次
              </p>
              <p>
                本次尝试已处理 {batch.attempt_progress.processed}/
                {batch.attempt_progress.total}
                ；累计结果按唯一图片计算，不累加尝试次数。
              </p>
              <h4>原动作累计结果</h4>
              <CountSummary counts={batch.apply_counts} />
              {batch.phase === "UNDO" && (
                <>
                  <h4>撤销累计结果</h4>
                  <CountSummary counts={batch.undo_counts} undo />
                  <p>
                    已进入撤销，原动作的剩余项不能再执行。已撤销项不会再次反向恢复。
                  </p>
                </>
              )}
              {batch.error && (
                <p role="alert">
                  {batch.error.code} · {batch.error.message}
                </p>
              )}
              {!readable && (
                <p role="alert">
                  当前状态未核验；旧回执不代表最新版本，刷新成功前不能继续控制。
                </p>
              )}
              <div className="toolbar">
                <button
                  disabled={
                    !enabled ||
                    locked ||
                    !readable ||
                    !batch.available_actions.cancel.allowed
                  }
                  onClick={() => void control("cancel")}
                >
                  {batch.phase === "UNDO" ? "取消后续撤销" : "取消后续处理"}
                </button>
                <button
                  disabled={
                    !enabled ||
                    locked ||
                    !readable ||
                    !batch.available_actions.retry.allowed
                  }
                  onClick={() => void control("retry")}
                >
                  {batch.phase === "UNDO" ? "继续撤销未完成项" : "重试剩余项"}
                </button>
              </div>
              <p>
                取消只停止后续项，已保存的事实保留。重试仍使用原范围和原版本，不覆盖冲突。
              </p>
              {batch.available_actions.undo.allowed && (
                <div className="notice">
                  <label>
                    <input
                      type="checkbox"
                      checked={undoConfirmed}
                      disabled={locked || !readable || !enabled}
                      onChange={(e) => setUndoConfirmed(e.target.checked)}
                    />
                    确认撤销原批最多 {batch.apply_counts.success}{" "}
                    个成功变更；后续编辑或资格变化可能跳过，开始后永久停止原动作剩余项
                  </label>
                  <button
                    disabled={!enabled || locked || !readable || !undoConfirmed}
                    onClick={() => void control("undo")}
                  >
                    开始撤销此批次
                  </button>
                </div>
              )}
              <details open>
                <summary>逐项结果（不显示图片或备注正文）</summary>
                <label>
                  结果阶段
                  <select
                    aria-label="结果阶段"
                    value={itemPhase}
                    onChange={(e) => setItemPhase(e.target.value as Phase)}
                  >
                    <option value="APPLY">原动作</option>
                    <option value="UNDO">撤销</option>
                  </select>
                </label>
                <button
                  disabled={itemsBusy || !readable}
                  onClick={() => void loadItems()}
                >
                  刷新逐项结果
                </button>
                {itemsError && (
                  <p role="alert">
                    逐项结果读取失败：{itemsError}。旧结果不能代替当前状态。
                  </p>
                )}
                {itemsBusy && <p>正在读取逐项结果，已显示项目等待刷新…</p>}
                <ul>
                  {items.map((item) => (
                    <li key={item.asset_id}>
                      #{item.ordinal + 1} · {item.asset_id} ·{" "}
                      {itemPhase === "UNDO" && item.outcome === "SUCCESS"
                        ? "已撤销"
                        : outcomeNames[item.outcome] || item.outcome}
                      {item.reason_code ? ` · ${item.reason_code}` : ""}
                    </li>
                  ))}
                </ul>
                {next && (
                  <button
                    disabled={itemsBusy || !readable}
                    onClick={() => void loadItems(next)}
                  >
                    更多逐项结果
                  </button>
                )}
              </details>
              <details>
                <summary>尝试历史</summary>
                <button
                  disabled={attemptsBusy}
                  onClick={() => void loadAttempts()}
                >
                  刷新尝试历史
                </button>
                {attemptsError && (
                  <p role="alert">尝试历史读取失败：{attemptsError}</p>
                )}
                <ul>
                  {attempts.map((a) => (
                    <li key={a.attempt_id}>
                      {a.attempt_id} · {a.mode === "UNDO" ? "撤销" : "执行"} ·{" "}
                      {stateNames[a.job_state] || a.job_state} · 固定{" "}
                      {a.target_count} 项
                      {a.retry_of_attempt_id ? " · 继续原尝试" : ""}
                    </li>
                  ))}
                </ul>
              </details>
            </>
          )}
        </div>
      )}
      <details open={!batchId && !selectionId}>
        <summary>整理批次历史</summary>
        <button
          disabled={!enabled || historyBusy}
          onClick={() => void loadHistory()}
        >
          刷新整理历史
        </button>
        {historyError && <p role="alert">整理历史读取失败：{historyError}</p>}
        <ul>
          {history.map((b) => (
            <li key={b.batch_id}>
              <button
                disabled={locked}
                onClick={() => go(`organization-batches/${b.batch_id}`)}
              >
                {b.batch_id.slice(0, 8)} · {actionName(b)} ·{" "}
                {b.original_target_count} 张 ·{" "}
                {b.phase === "UNDO" ? "撤销" : "执行"} ·{" "}
                {stateNames[b.state] || b.state}
              </button>
            </li>
          ))}
        </ul>
        {historyNext && (
          <button
            disabled={historyBusy}
            onClick={() => void loadHistory(historyNext)}
          >
            更多整理历史
          </button>
        )}
      </details>
    </section>
  );
}
