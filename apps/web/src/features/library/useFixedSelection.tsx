import { useEffect, useRef, useState } from "react";
import {
  APIError,
  Library,
  canonical,
  mutate,
  request,
  resolvePending,
} from "../../shared/api";
import { PreparePreviews } from "./PreparePreviews";
import { savedOperation } from "../../shared/savedOperation";
import type { Query, Row } from "./BrowsePage";

export type SelectionContext = {
  store_id: string;
  catalog: number;
  asset_user: number;
};
export type LoadedPage = {
  ids: string[];
  cursor: string | null;
  limit: number;
};
type Mode = "EXPLICIT_IDS" | "CURRENT_PAGE" | "ALL_MATCHING";
type Origin = {
  query: Query;
  context: SelectionContext;
  page: LoadedPage;
  count: number;
};
type Prepare = {
  selection_schema_version: 1;
  scope: Mode;
  query: Query;
  asset_ids: string[];
  page_cursor: string | null;
  page_limit: number;
  expected_store_id: string;
  expected_catalog_revision: number;
  expected_asset_user_revision: number;
};
type Recovery =
  | {
      kind: "CREATE";
      path: string;
      base: Prepare;
      directoryText: boolean;
      pathText: boolean;
    }
  | { kind: "CANCEL"; path: string; body: { expected_revision: number } }
  | { kind: "LOOKUP"; path: string };
type Snapshot = {
  selection_id: string;
  selection_schema_version?: number;
  album_id?: string;
  revision: number;
  scope: Mode;
  state: string;
  job_state: string;
  query: Query;
  context: SelectionContext;
  item_count: number | null;
  input_checksum: string;
  input_identity_hash: string;
  snapshot_checksum: string | null;
  expires_at: number | null;
  cancel_requested: boolean;
  usage?: { owner: string; batch_id: string; command_checksum: string } | null;
  progress: { processed?: number; total?: number };
  error: { code: string; message: string } | null;
  available_actions: {
    cancel: { allowed: boolean };
    execute: { allowed: boolean };
  };
};
type Item = {
  asset_id: string;
  ordinal: number;
  eligibility: string;
  file_revision: number;
  organization_revision: number;
};
const BOX = "pvi.fixed-selection.pending";
export function pendingFixedSelection(): boolean {
  try {
    const p = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    return (
      p?.method === "POST" &&
      /^\/api\/asset-selections(?:\/[^/]+\/cancel)?$/.test(p.path)
    );
  } catch {
    return false;
  }
}
function restored(): Recovery | null {
  if (!pendingFixedSelection()) return null;
  const pending = JSON.parse(sessionStorage.getItem("pvi.pending")!);
  const lookup: Recovery = { kind: "LOOKUP", path: pending.path };
  try {
    const r = JSON.parse(sessionStorage.getItem(BOX) || "null");
    if (r?.path !== pending.path) return lookup;
    if (r.kind === "CANCEL")
      return /^\/api\/asset-selections\/[^/]+\/cancel$/.test(r.path) &&
        Number.isSafeInteger(r.body?.expected_revision) &&
        r.body.expected_revision > 0
        ? r
        : lookup;
    if (r.kind !== "CREATE" || r.path !== "/api/asset-selections")
      return lookup;
    const base = r.base,
      query = base?.query;
    const strings = (value: unknown): value is string[] =>
      Array.isArray(value) && value.every((v) => typeof v === "string");
    const natural = (value: unknown) =>
      Number.isSafeInteger(value) && Number(value) >= 0;
    const valid =
      base?.selection_schema_version === 1 &&
      ["EXPLICIT_IDS", "CURRENT_PAGE", "ALL_MATCHING"].includes(base.scope) &&
      strings(base.asset_ids) &&
      base.asset_ids.length <= 10000 &&
      (base.page_cursor === null || typeof base.page_cursor === "string") &&
      natural(base.page_limit) &&
      base.page_limit >= 1 &&
      base.page_limit <= 200 &&
      typeof base.expected_store_id === "string" &&
      base.expected_store_id.length > 0 &&
      natural(base.expected_catalog_revision) &&
      natural(base.expected_asset_user_revision) &&
      typeof r.directoryText === "boolean" &&
      typeof r.pathText === "boolean" &&
      query &&
      strings(query.library_ids) &&
      strings(query.formats) &&
      (query.directory === null || typeof query.directory === "string") &&
      typeof query.path_text === "string" &&
      typeof query.recursive === "boolean" &&
      (query.favorite === null || typeof query.favorite === "boolean") &&
      typeof query.sort === "string" &&
      [
        "min_bytes",
        "max_bytes",
        "min_width",
        "max_width",
        "min_height",
        "max_height",
      ].every((key) => query[key] === null || natural(query[key])) &&
      ["modified_from", "modified_before"].every(
        (key) =>
          query[key] === null ||
          (typeof query[key] === "string" &&
            Number.isFinite(Date.parse(query[key]))),
      );
    return valid ? r : lookup;
  } catch {
    // A valid request key remains recoverable even when owner metadata is damaged.
    return lookup;
  }
}
const stateLabel: Record<string, string> = {
  PREPARING: "正在准备",
  READY: "已冻结",
  FAILED: "准备失败",
  CANCELLED: "已取消",
  EXPIRED: "已过期",
};
const scopeLabel: Record<Mode, string> = {
  EXPLICIT_IDS: "勾选项",
  CURRENT_PAGE: "当前页（最近加载页）",
  ALL_MATCHING: "当前条件全部",
};
const eligibility: Record<string, string> = {
  AVAILABLE: "最近登记可用",
  HIDDEN: "已隐藏，不显示预览",
  FILE_UNAVAILABLE: "文件登记不可用",
  CONTENT_CHANGED: "内容身份已变化",
  LIBRARY_DISABLED: "图库已停用",
  FILE_CONTEXT_CHANGED: "文件或图库版本已变化",
  ORGANIZATION_CHANGED: "收藏备注已变化",
};

export function useFixedSelection({
  enabled,
  batchEnabled,
  manualEnabled,
  tagBatchEnabled = false,
  explicitOnly = false,
  layered = false,
  rows,
  query,
  context,
  page,
  total,
  readBusy,
  readError,
  selectionId,
  navigate,
  onError,
  libraries,
}: {
  enabled: boolean;
  batchEnabled: boolean;
  manualEnabled: boolean;
  tagBatchEnabled?: boolean;
  explicitOnly?: boolean;
  layered?: boolean;
  rows: Row[];
  query: Query;
  context: SelectionContext | null;
  page: LoadedPage | null;
  total: number | null;
  readBusy: boolean;
  readError: boolean;
  selectionId: string | null;
  navigate: (route: string) => void;
  onError: (e: unknown) => void;
  libraries: Library[];
}) {
  const [ids, setIds] = useState<string[]>([]),
    [mode, setMode] = useState<Mode>("EXPLICIT_IDS"),
    [origin, setOrigin] = useState<Origin | null>(null),
    [saved, setSaved] = useState(false);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null),
    [items, setItems] = useState<Item[]>([]),
    [next, setNext] = useState<string | null>(null),
    [history, setHistory] = useState<Snapshot[]>([]),
    [historyNext, setHistoryNext] = useState<string | null>(null);
  const [busy, setBusy] = useState(false),
    [loading, setLoading] = useState(false),
    [historyBusy, setHistoryBusy] = useState(false),
    [itemsBusy, setItemsBusy] = useState(false),
    [readable, setReadable] = useState(false);
  const [pending, setPending] = useState<Recovery | null>(restored),
    [directory, setDirectory] = useState(""),
    [pathText, setPathText] = useState("");
  const [message, setMessage] = useState(""),
    [error, setError] = useState(""),
    [itemsError, setItemsError] = useState(""),
    [historyError, setHistoryError] = useState(""),
    [change, setChange] = useState<{
      apply: () => void;
      clearOnly?: boolean;
    } | null>(null);
  const lock = useRef(false),
    alive = useRef(true),
    ticket = useRef(0),
    itemTicket = useRef(0),
    historyTicket = useRef(0),
    flight = useRef<{ id: string; ticket: number } | null>(null),
    currentId = useRef(selectionId),
    anchor = useRef<string | null>(null),
    originalBody = useRef<object | null>(null);
  currentId.current = selectionId;
  const latest = useRef({ pending, busy, origin, saved, ids, mode, change });
  latest.current = { pending, busy, origin, saved, ids, mode, change };
  const hasDraft = Boolean(origin && (mode === "ALL_MATCHING" || ids.length));
  const foreignPending =
    Boolean(sessionStorage.getItem("pvi.pending")) && !pendingFixedSelection();
  const locked = busy || Boolean(pending) || foreignPending;
  const different = Boolean(
    origin && canonical(origin.query) !== canonical(query),
  );
  const stale = Boolean(
    origin && context && canonical(origin.context) !== canonical(context),
  );
  function fail(e: unknown) {
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setError(`${(e as APIError).code || "ERROR"} · ${(e as Error).message}`);
    onError(e);
  }
  function clear() {
    if (locked) return;
    setIds([]);
    setOrigin(null);
    setSaved(false);
    anchor.current = null;
    setMode("EXPLICIT_IDS");
  }
  function getOrigin(): Origin | null {
    return context && page
      ? {
          query: JSON.parse(JSON.stringify(query)),
          context: { ...context },
          page: { ...page, ids: [...page.ids] },
          count: total || 0,
        }
      : null;
  }
  function choose(nextMode: Mode) {
    if (locked || change || readBusy || readError || !context || !page) return;
    const source = getOrigin();
    if (!source) return;
    if (explicitOnly && nextMode === "ALL_MATCHING") return;
    if (explicitOnly && nextMode === "CURRENT_PAGE" && page.ids.length > 200)
      return;
    setMode(explicitOnly ? "EXPLICIT_IDS" : nextMode);
    setOrigin(source);
    setIds(nextMode === "CURRENT_PAGE" ? [...page.ids] : []);
    setSaved(false);
    anchor.current = null;
    setError("");
  }
  function toggle(id: string, shift: boolean) {
    if (
      locked ||
      change ||
      readBusy ||
      readError ||
      different ||
      stale ||
      (mode === "ALL_MATCHING" && hasDraft)
    )
      return;
    const source = origin || getOrigin();
    if (!source) return;
    const values = new Set(
      mode === "ALL_MATCHING" ? rows.map((r) => r.asset_id) : ids,
    );
    const begin = rows.findIndex((r) => r.asset_id === anchor.current),
      end = rows.findIndex((r) => r.asset_id === id);
    const targets =
      shift && begin >= 0 && end >= 0
        ? rows
            .slice(Math.min(begin, end), Math.max(begin, end) + 1)
            .map((r) => r.asset_id)
        : [id];
    const remove = values.has(id);
    for (const target of targets)
      remove ? values.delete(target) : values.add(target);
    if (values.size > (explicitOnly ? 200 : 10000)) {
      setError(
        `单次最多选择${explicitOnly ? 200 : 10000}张图片，不会截断目标。`,
      );
      return;
    }
    setIds([...values]);
    setMode("EXPLICIT_IDS");
    setOrigin(values.size ? source : null);
    setSaved(false);
    anchor.current = values.size ? id : null;
  }
  function canOperate() {
    if (latest.current.change) {
      setMessage("请先完成选择范围变更确认。");
      return false;
    }
    if (lock.current || latest.current.pending) {
      setMessage("请先查证固定选择操作。");
      return false;
    }
    return true;
  }
  function canLeave() {
    if (!canOperate()) return false;
    const s = latest.current;
    return (
      !s.origin ||
      s.saved ||
      (!s.ids.length && s.mode !== "ALL_MATCHING") ||
      window.confirm("选择尚未冻结，离开会丢失本地勾选。是否离开？")
    );
  }
  function beforeQuery(nextQuery: Query, apply: () => void, clearOnly = false) {
    if (!canOperate()) return;
    if (hasDraft && (clearOnly || canonical(query) !== canonical(nextQuery))) {
      setChange({ apply, clearOnly });
      return;
    }
    apply();
  }
  useEffect(() => {
    alive.current = true;
    const before = (e: BeforeUnloadEvent) => {
      const s = latest.current;
      if (
        lock.current ||
        s.pending ||
        (s.origin && !s.saved && (s.ids.length || s.mode === "ALL_MATCHING"))
      )
        e.preventDefault();
    };
    window.addEventListener("beforeunload", before);
    return () => {
      alive.current = false;
      ticket.current++;
      itemTicket.current++;
      historyTicket.current++;
      flight.current = null;
      window.removeEventListener("beforeunload", before);
    };
  }, []);
  async function loadSnapshot() {
    if (!enabled || !selectionId || flight.current?.id === selectionId) return;
    const own = ++ticket.current,
      id = selectionId;
    flight.current = { id, ticket: own };
    setLoading(true);
    try {
      const result = await request<Snapshot>(`/api/asset-selections/${id}`);
      if (own !== ticket.current || id !== currentId.current || !alive.current)
        return;
      if (
        result.selection_schema_version !== undefined &&
        result.selection_schema_version !== 1
      )
        throw new APIError(
          "SELECTION_PURPOSE_MISMATCH",
          "此为手动相册移除专用选择，请返回对应手动相册查看。",
          409,
        );
      if (result.selection_id !== id)
        throw new APIError(
          "SELECTION_CONTEXT_MISMATCH",
          "快照结果与当前选择不一致",
          409,
        );
      setSnapshot(result);
      setReadable(true);
      setError("");
    } catch (e) {
      if (own === ticket.current && alive.current) {
        setReadable(false);
        fail(e);
      }
    } finally {
      if (flight.current?.ticket === own) flight.current = null;
      if (own === ticket.current && alive.current) setLoading(false);
    }
  }
  async function loadItems(cursor: string | null = null) {
    if (!enabled || !selectionId) return;
    const own = ++itemTicket.current,
      id = selectionId;
    setItemsBusy(true);
    setItemsError("");
    try {
      const result = await request<{
        items: Item[];
        next_cursor: string | null;
        snapshot_checksum: string;
      }>(
        `/api/asset-selections/${id}/items?limit=50${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (
        own !== itemTicket.current ||
        id !== currentId.current ||
        !alive.current
      )
        return;
      if (result.snapshot_checksum !== snapshot?.snapshot_checksum)
        throw new APIError(
          "SELECTION_CONTEXT_MISMATCH",
          "快照项目与当前选择不一致",
          409,
        );
      setItems((old) => (cursor ? [...old, ...result.items] : result.items));
      setNext(result.next_cursor);
    } catch (e) {
      if (own === itemTicket.current && alive.current) {
        setItemsError(
          `${(e as APIError).code || "ERROR"} · ${(e as Error).message}`,
        );
        onError(e);
      }
    } finally {
      if (own === itemTicket.current && alive.current) setItemsBusy(false);
    }
  }
  async function loadHistory(cursor: string | null = null) {
    if (!enabled) return;
    const own = ++historyTicket.current;
    setHistoryBusy(true);
    setHistoryError("");
    try {
      const result = await request<{
        items: Snapshot[];
        next_cursor: string | null;
      }>(
        `/api/asset-selections?limit=20${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (own !== historyTicket.current || !alive.current) return;
      setHistory((old) => (cursor ? [...old, ...result.items] : result.items));
      setHistoryNext(result.next_cursor);
    } catch (e) {
      if (own === historyTicket.current && alive.current) {
        setHistoryError(
          `${(e as APIError).code || "ERROR"} · ${(e as Error).message}`,
        );
        if (e instanceof APIError && e.code === "CURSOR_STALE")
          setHistoryNext(null);
        onError(e);
      }
    } finally {
      if (own === historyTicket.current && alive.current) setHistoryBusy(false);
    }
  }
  useEffect(() => {
    setSnapshot(null);
    setItems([]);
    setNext(null);
    setItemsError("");
    setReadable(false);
    void loadSnapshot();
    return () => {
      ticket.current++;
      itemTicket.current++;
      flight.current = null;
    };
  }, [selectionId, enabled]);
  useEffect(() => {
    if (snapshot?.snapshot_checksum) void loadItems();
  }, [snapshot?.snapshot_checksum, selectionId]);
  useEffect(() => {
    if (!snapshot || busy || !["PREPARING", "READY"].includes(snapshot.state))
      return;
    const timer = setInterval(() => void loadSnapshot(), 2000);
    return () => clearInterval(timer);
  }, [snapshot?.state, selectionId, busy]);
  function preparedBody(): Prepare | null {
    if (!origin) return null;
    return {
      selection_schema_version: 1,
      scope: mode,
      query: origin.query,
      asset_ids: mode === "ALL_MATCHING" ? [] : ids,
      page_cursor: mode === "CURRENT_PAGE" ? origin.page.cursor : null,
      page_limit: mode === "CURRENT_PAGE" ? origin.page.limit : 30,
      expected_store_id: origin.context.store_id,
      expected_catalog_revision: origin.context.catalog,
      expected_asset_user_revision: origin.context.asset_user,
    };
  }
  async function verifyReceipt(
    result: Snapshot,
    path: string,
    recovery: Recovery | null,
    requestHash?: string,
  ) {
    if (
      !result ||
      typeof result.selection_id !== "string" ||
      !result.selection_id
    )
      throw new APIError(
        "SELECTION_RESULT_INVALID",
        "选择回执缺少身份，请查证",
      );
    const mismatch = () => {
      throw new APIError(
        "SELECTION_CONTEXT_MISMATCH",
        "回执与原选择不一致",
        409,
      );
    };
    if (path !== "/api/asset-selections") {
      if (path.split("/")[3] !== result.selection_id) mismatch();
      return;
    }
    if (recovery?.kind !== "CREATE") return;
    const source = recovery.base;
    const bytes = await crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode(
        canonical({
          scope: source.scope,
          asset_ids: source.asset_ids,
          page_cursor: source.page_cursor,
          page_limit: source.page_limit,
        }),
      ),
    );
    const identity = Array.from(new Uint8Array(bytes), (b) =>
      b.toString(16).padStart(2, "0"),
    ).join("");
    if (result.input_identity_hash !== identity) mismatch();
    const submitted = {
      ...source,
      query: {
        ...source.query,
        directory: result.query?.directory,
        path_text: result.query?.path_text,
      },
    };
    const expectedHash =
      requestHash ||
      JSON.parse(sessionStorage.getItem("pvi.pending") || "null")?.request_hash;
    const submittedBytes = await crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode(canonical(submitted)),
    );
    const submittedHash = Array.from(new Uint8Array(submittedBytes), (b) =>
      b.toString(16).padStart(2, "0"),
    ).join("");
    if (!expectedHash || submittedHash !== expectedHash) mismatch();
    const normalized = (query: Query) => {
      const value = { ...query };
      // Paths are intentionally absent from reload recovery metadata.
      value.directory = source.query.directory;
      value.path_text = "";
      for (const key of ["modified_from", "modified_before"] as const)
        if (value[key]) value[key] = new Date(value[key]!).toISOString();
      return canonical(value);
    };
    if (
      result.scope !== source.scope ||
      canonical(result.context) !==
        canonical({
          store_id: source.expected_store_id,
          catalog: source.expected_catalog_revision,
          asset_user: source.expected_asset_user_revision,
        }) ||
      !result.query ||
      (result.query.directory === null) !== (source.query.directory === null) ||
      normalized(result.query) !== normalized(source.query)
    )
      mismatch();
  }
  function confirmed(result: Snapshot, path: string) {
    setPending(null);
    if (path === "/api/asset-selections") setSaved(true);
    setMessage("固定选择请求已保存；冻结完成不代表执行了整理。");
    navigate(
      result.selection_schema_version === 2 && result.album_id
        ? `manual-albums/${result.album_id}`
        : `browse/selections/${result.selection_id}`,
    );
  }
  async function write(path: string, body: object, metadata: Recovery) {
    if (lock.current) return;
    if (foreignPending) {
      setMessage("请先恢复其他页面的未知操作。");
      return;
    }
    lock.current = true;
    ticket.current++;
    flight.current = null;
    setBusy(true);
    setError("");
    if (!pendingFixedSelection()) originalBody.current = body;
    try {
      const result = await savedOperation<Snapshot, Recovery>({
        path,
        body,
        storageKey: BOX,
        metadata,
        send: (target, payload) =>
          mutate<Snapshot>(target, payload, (result) =>
            verifyReceipt(result, target, metadata),
          ),
        confirmed: (result) => confirmed(result, path),
        refresh: async () => {
          if (currentId.current === selectionId) await loadSnapshot();
        },
      });
      if (!alive.current) return;
      if (result.state === "UNKNOWN") {
        setPending(result.metadata);
        setMessage("选择请求结果待确认；请查证或原请求重试。");
      } else if (result.state === "REJECTED") {
        setPending(null);
        setMessage("未保存，请核对原查询和水位后重新选择。");
        await loadSnapshot();
      } else if (result.state === "REFRESH_FAILED")
        setMessage("请求已保存，但结果读取失败，请刷新快照。");
      if (result.state !== "SAVED") fail(result.error);
    } catch (e) {
      if (alive.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function prepare() {
    const body = preparedBody();
    if (!body || locked || change) return;
    const base: Prepare = {
      ...body,
      query: {
        ...body.query,
        directory: body.query.directory === null ? null : "",
        path_text: "",
      },
    };
    await write("/api/asset-selections", body, {
      kind: "CREATE",
      path: "/api/asset-selections",
      base,
      directoryText: Boolean(body.query.directory),
      pathText: Boolean(body.query.path_text),
    });
  }
  async function resolve() {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    ticket.current++;
    flight.current = null;
    const originalPending = sessionStorage.getItem("pvi.pending");
    const recovery = pending;
    try {
      const result = (await resolvePending()) as {
        state: string;
        result?: Snapshot;
      };
      if (!alive.current) return;
      if (result.state === "FOUND" && result.result) {
        await verifyReceipt(
          result.result,
          recovery!.path,
          recovery,
          originalPending
            ? JSON.parse(originalPending).request_hash
            : undefined,
        );
        sessionStorage.removeItem(BOX);
        confirmed(result.result, recovery!.path);
        await loadSnapshot();
      } else
        setMessage(
          "尚无回执不代表未提交。原ID与水位保持不变，请重填原目录/关键词并使用原请求重试。",
        );
    } catch (e) {
      if (originalPending)
        sessionStorage.setItem("pvi.pending", originalPending);
      if (alive.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function retry() {
    if (!pending || pending.kind === "LOOKUP") return;
    const body =
      originalBody.current ||
      (pending.kind === "CANCEL"
        ? pending.body
        : {
            ...pending.base,
            query: {
              ...pending.base.query,
              directory: pending.directoryText
                ? directory
                : pending.base.query.directory,
              path_text: pending.pathText ? pathText : "",
            },
          });
    await write(pending.path, body, pending);
  }
  const panel =
    !enabled && !pending ? null : (
      <section className="panel fixed-selection" aria-label="固定选择快照">
        <h3>跨页选择与固定快照</h3>
        <p>
          快照只冻结已入库身份和版本，不读取原图；批量收藏备注和手动相册成员修改都需另行确认。
        </p>
        {message && <p role="status">{message}</p>}
        {error && <p role="alert">{error}</p>}
        {!enabled && (
          <p>当前服务未开放固定选择；恢复信息保留，请使用匹配版本。</p>
        )}
        {foreignPending && <p role="alert">其他页面有待确认操作，请先恢复。</p>}
        <p>
          {hasDraft
            ? `${scopeLabel[mode]} · ${mode === "ALL_MATCHING" ? origin!.count : ids.length} 张唯一图片 · ${saved ? "请求已保存" : "尚未冻结"}`
            : "尚未选择图片"}
        </p>
        {different && (
          <p role="alert">
            保留的是原查询范围，当前新范围不能追加勾选；重新选择需清空或改选当前页。
          </p>
        )}
        {stale && (
          <p role="alert">
            已选结果的水位已变化，请按当前结果重新选择，不会自动更换目标版本。
          </p>
        )}
        <div className="toolbar">
          <button
            disabled={
              !enabled ||
              locked ||
              Boolean(change) ||
              readBusy ||
              readError ||
              !page?.ids.length
            }
            onClick={() => choose("CURRENT_PAGE")}
          >
            选择当前页（最近加载 {page?.ids.length || 0} 项）
          </button>
          <button
            disabled={
              !enabled ||
              locked ||
              Boolean(change) ||
              readBusy ||
              readError ||
              explicitOnly ||
              !total ||
              total > 10000
            }
            onClick={() => choose("ALL_MATCHING")}
          >
            选择当前条件全部（{total ?? "未知"} 项）
          </button>
          <button
            disabled={locked || Boolean(change) || !hasDraft}
            onClick={clear}
          >
            清空选择
          </button>
          <button
            className="primary"
            disabled={
              !enabled ||
              locked ||
              Boolean(change) ||
              !hasDraft ||
              stale ||
              (mode !== "ALL_MATCHING" && !ids.length)
            }
            onClick={() => void prepare()}
          >
            冻结所选范围
          </button>
        </div>
        {explicitOnly && (
          <p>
            标签组合结果仅冻结显式勾选的图片，最多200张；不支持条件全部。应用不同标签条件须清空原勾选。
          </p>
        )}
        <p>
          Shift仅扩选已加载的排序区间；最多10000张，条件全部超过上限时请缩小范围。全部条件模式不支持逐项排除，需清空后改为勾选项。
        </p>
        {change && (
          <div className="notice" role="group" aria-label="选择范围变更">
            <p>查询条件已改变，如何处理原选择？</p>
            <button
              disabled={locked}
              onClick={() => {
                clear();
                const apply = change.apply;
                setChange(null);
                apply();
              }}
            >
              清空选择并应用
            </button>
            {!change.clearOnly && (
              <button
                disabled={locked}
                onClick={() => {
                  const apply = change.apply;
                  setChange(null);
                  apply();
                }}
              >
                保留原选择并应用
              </button>
            )}
            <button disabled={locked} onClick={() => setChange(null)}>
              取消条件变更
            </button>
          </div>
        )}
        {pending && (
          <div className="notice">
            <h4>固定选择请求待确认</h4>
            <button disabled={busy} onClick={() => void resolve()}>
              查证固定选择
            </button>
            {pending.kind === "CREATE" && !originalBody.current && (
              <>
                <p>
                  原ID、水位和非文本筛选已保存；目录及关键词正文未存入浏览器。
                </p>
                {pending.directoryText && (
                  <label>
                    原目录（根内相对路径）
                    <input
                      value={directory}
                      onChange={(e) => setDirectory(e.target.value)}
                    />
                  </label>
                )}
                {pending.pathText && (
                  <label>
                    原路径关键词
                    <input
                      value={pathText}
                      onChange={(e) => setPathText(e.target.value)}
                    />
                  </label>
                )}
              </>
            )}
            {pending.kind !== "LOOKUP" && (
              <button disabled={busy || !enabled} onClick={() => void retry()}>
                重试原固定选择请求
              </button>
            )}
            {pending.kind === "LOOKUP" && (
              <p>原输入恢复信息缺失；保留原请求查证，不以新请求替代。</p>
            )}
          </div>
        )}
        {selectionId && (
          <div className="panel">
            <h4>固定选择 {selectionId.slice(0, 8)}</h4>
            <button
              disabled={busy || loading || !enabled}
              onClick={() => void loadSnapshot()}
            >
              刷新快照状态
            </button>
            {loading && <p role="status">正在读取快照…</p>}
            {snapshot && (
              <>
                <p aria-live="polite">
                  {snapshot.state === "PREPARING" &&
                  snapshot.job_state === "QUEUED"
                    ? "排队等待工作进程"
                    : stateLabel[snapshot.state] || snapshot.state}{" "}
                  · {scopeLabel[snapshot.scope]} ·{" "}
                  {snapshot.item_count === null
                    ? snapshot.job_state === "QUEUED"
                      ? "尚未开始"
                      : `已处理 ${snapshot.progress.processed || 0} 项，尚无快照`
                    : `固定 ${snapshot.item_count} 张图片`}
                </p>
                <p>
                  原范围：
                  {snapshot.query.library_ids.length
                    ? snapshot.query.library_ids
                        .map(
                          (id) =>
                            libraries.find((l) => l.library_id === id)
                              ?.display_name || id,
                        )
                        .join("、")
                    : "全部启用图库"}
                  ；目录 {snapshot.query.directory ?? "不限"}；关键词{" "}
                  {snapshot.query.path_text || "无"}；排序 {snapshot.query.sort}
                </p>
                <p>
                  收藏：
                  {snapshot.query.favorite === null
                    ? "全部"
                    : snapshot.query.favorite
                      ? "仅收藏"
                      : "未收藏"}
                  ；格式：{snapshot.query.formats.join(" / ") || "全部"}；
                  {snapshot.query.directory !== null
                    ? snapshot.query.recursive
                      ? "包含子目录"
                      : "仅当前层"
                    : "不限目录层级"}
                  。
                </p>
                <p>
                  字节：{snapshot.query.min_bytes ?? "不限"} 至{" "}
                  {snapshot.query.max_bytes ?? "不限"}；宽：
                  {snapshot.query.min_width ?? "不限"} 至{" "}
                  {snapshot.query.max_width ?? "不限"}；高：
                  {snapshot.query.min_height ?? "不限"} 至{" "}
                  {snapshot.query.max_height ?? "不限"}。
                </p>
                <p>
                  修改时间：
                  {snapshot.query.modified_from
                    ? new Date(snapshot.query.modified_from).toLocaleString()
                    : "不限"}{" "}
                  至（不含）
                  {snapshot.query.modified_before
                    ? new Date(snapshot.query.modified_before).toLocaleString()
                    : "不限"}
                  。
                </p>
                {snapshot.error && (
                  <p role="alert">
                    {snapshot.error.code} · {snapshot.error.message}
                  </p>
                )}
                {snapshot.cancel_requested &&
                  snapshot.state === "PREPARING" && (
                    <p>取消中，等待工作进程确认。</p>
                  )}
                {snapshot.expires_at && (
                  <p>
                    首次接受有效期至{" "}
                    {new Date(snapshot.expires_at * 1000).toLocaleString()}
                    ；快照本身不执行整理。
                  </p>
                )}
                <button
                  disabled={
                    locked ||
                    Boolean(change) ||
                    !readable ||
                    !snapshot.available_actions.cancel.allowed
                  }
                  onClick={() =>
                    void write(
                      `/api/asset-selections/${selectionId}/cancel`,
                      { expected_revision: snapshot.revision },
                      {
                        kind: "CANCEL",
                        path: `/api/asset-selections/${selectionId}/cancel`,
                        body: { expected_revision: snapshot.revision },
                      },
                    )
                  }
                >
                  {snapshot.state === "READY" ? "使快照失效" : "取消选择准备"}
                </button>
                {layered &&
                  snapshot.state === "READY" &&
                  snapshot.snapshot_checksum && (
                    <PreparePreviews
                      key={snapshot.selection_id}
                      storeId={snapshot.context.store_id}
                      selectionId={snapshot.selection_id}
                      revision={snapshot.revision}
                      checksum={snapshot.snapshot_checksum}
                      disabled={locked || Boolean(change) || !readable}
                      navigate={navigate}
                    />
                  )}
                {snapshot.usage ? (
                  <p>
                    快照已接受，不可重复使用。
                    <button
                      disabled={locked || Boolean(change)}
                      onClick={() => {
                        if (canLeave())
                          navigate(
                            snapshot.usage!.owner ===
                              "collections.manual_members"
                              ? `manual-member-batches/${snapshot.usage!.batch_id}`
                              : `organization-batches/${snapshot.usage!.batch_id}`,
                          );
                      }}
                    >
                      打开整理批次
                    </button>
                  </p>
                ) : (
                  batchEnabled &&
                  snapshot.snapshot_checksum && (
                    <button
                      disabled={
                        locked ||
                        Boolean(change) ||
                        !readable ||
                        snapshot.state !== "READY" ||
                        !snapshot.available_actions.execute.allowed
                      }
                      onClick={() => {
                        if (canLeave())
                          navigate(
                            `organization-batches/new/${snapshot.selection_id}`,
                          );
                      }}
                    >
                      批量收藏与备注
                    </button>
                  )
                )}
                {manualEnabled &&
                  !snapshot.usage &&
                  snapshot.state === "READY" && (
                    <button
                      disabled={locked || Boolean(change) || !readable}
                      onClick={() => {
                        if (canLeave())
                          navigate(
                            `manual-albums/select/${snapshot.selection_id}`,
                          );
                      }}
                    >
                      加入或移出手动相册
                    </button>
                  )}
                {tagBatchEnabled &&
                  !snapshot.usage &&
                  snapshot.state === "READY" &&
                  snapshot.selection_schema_version === 1 &&
                  (snapshot.item_count || 0) <= 200 && (
                    <button
                      disabled={locked || Boolean(change) || !readable}
                      onClick={() => {
                        if (canLeave())
                          navigate(`batch-tags/${snapshot.selection_id}`);
                      }}
                    >
                      批量标签纠错（最多200张）
                    </button>
                  )}
                {snapshot.snapshot_checksum && (
                  <details>
                    <summary>查看快照项目与资格状态</summary>
                    {itemsError && (
                      <p role="alert">
                        快照项目读取失败：{itemsError}
                        。旧资格状态不代表当前状态，请刷新。
                      </p>
                    )}
                    <p>完整ID：{selectionId}</p>
                    <p>
                      快照 {snapshot.snapshot_checksum.slice(0, 16)} ·
                      下列仅为身份/版本与最近登记资格，不显示图片或备注。
                    </p>
                    <button
                      disabled={itemsBusy}
                      onClick={() => void loadItems()}
                    >
                      刷新快照项目
                    </button>
                    <ul>
                      {items.map((item) => (
                        <li key={item.asset_id}>
                          #{item.ordinal + 1} · {item.asset_id} ·{" "}
                          {eligibility[item.eligibility] || item.eligibility}
                        </li>
                      ))}
                    </ul>
                    {next && (
                      <button
                        disabled={itemsBusy}
                        onClick={() => void loadItems(next)}
                      >
                        更多快照项目
                      </button>
                    )}
                  </details>
                )}
              </>
            )}
          </div>
        )}
        <details>
          <summary>固定选择历史</summary>
          {historyError && (
            <p role="alert">
              选择历史读取失败：{historyError}。请刷新选择历史。
            </p>
          )}
          <button
            disabled={!enabled || historyBusy}
            onClick={() => void loadHistory()}
          >
            刷新选择历史
          </button>
          <ul>
            {history.map((s) => (
              <li key={s.selection_id}>
                <button
                  disabled={locked}
                  onClick={() =>
                    navigate(`browse/selections/${s.selection_id}`)
                  }
                >
                  {s.selection_id.slice(0, 8)} ·{" "}
                  {stateLabel[s.state] || s.state} · {s.item_count ?? "未冻结"}{" "}
                  项
                </button>
              </li>
            ))}
          </ul>
          {historyNext && (
            <button
              disabled={historyBusy}
              onClick={() => void loadHistory(historyNext)}
            >
              更多选择历史
            </button>
          )}
        </details>
      </section>
    );
  return {
    panel,
    locked,
    canOperate,
    canLeave,
    beforeQuery,
    changing: Boolean(change),
    toggle,
    isSelected: (id: string) =>
      mode === "ALL_MATCHING" ? !different && hasDraft : ids.includes(id),
    canToggle:
      enabled &&
      !locked &&
      !change &&
      !readBusy &&
      !readError &&
      !different &&
      !stale &&
      !(mode === "ALL_MATCHING" && hasDraft),
  };
}
