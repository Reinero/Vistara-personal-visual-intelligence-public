import { useEffect, useRef, useState } from "react";
import { APIError, canonical, mutate, request } from "../../shared/api";
import { SourceState } from "../../shared/SourceScope";
import { savedOperation } from "../../shared/savedOperation";

const PATH = "/api/tags/corrections/v2/batch";
const BOX = "pvi.batch-tags.pending";
const HISTORY = "pvi.batch-tags.receipts";
type Selection = {
  selection_id: string;
  snapshot_checksum: string;
  revision: number;
  state: string;
  item_count: number;
  usage: unknown;
};
type Concept = { concept_id: string; display_name: string; slug: string };
type Command = {
  scope: "GLOBAL" | "SOURCE";
  model_source_id: string | null;
  target_key: Record<string, string>;
  action: "ADD_CONFIRMED" | "SUPPRESS_PREDICTION";
  context_kind: "PUBLISHED" | null;
  expected_profile_id: string | null;
  expected_source_set_id: string | null;
  reason: string;
};
type Target = { asset_id: string; expected_target_revision: number };
type Preview = {
  selection_id: string;
  snapshot_checksum: string;
  expected_selection_revision: number;
  command: Command;
  items: Target[];
  preview_checksum: string;
  eligibility: Record<string, string>;
};
type Receipt = {
  batch_correction_schema_version: number;
  operation_key: string;
  phase: "APPLY" | "UNDO";
  original_operation_key?: string;
  command: Command;
  results: {
    asset_id: string;
    outcome: string;
    reason_code?: string;
    event?: { event_id: string; revision: number };
  }[];
  success_count: number;
  result_checksum: string;
  rebuild: {
    job_id?: string;
    reason_code?: string;
    projection_status?: string;
  } | null;
};
type Recovery = { path: string; body: object };
type SavedKey = { key: string; path: string };
type RawTargets = {
  items: {
    label_id: string;
    label: string;
    category: string;
    target_key: Record<string, string>;
  }[];
  next_cursor: string | null;
  source_id: string;
  profile_id: string;
  source_set_id: string | null;
};
function stored<T>(name: string, fallback: T): T {
  try {
    return JSON.parse(sessionStorage.getItem(name) || "null") || fallback;
  } catch {
    return fallback;
  }
}
function restored(): Recovery | null {
  const metadata = stored<Recovery | null>(BOX, null);
  const pending = stored<{ path: string } | null>("pvi.pending", null);
  return metadata &&
    pending?.path === metadata.path &&
    [PATH, PATH + "/undo"].includes(metadata.path)
    ? metadata
    : null;
}
function historyRows(): SavedKey[] {
  const rows = stored<unknown>(HISTORY, []);
  return Array.isArray(rows)
    ? rows
        .filter(
          (r) =>
            r &&
            typeof r.key === "string" &&
            r.key.length <= 128 &&
            [PATH, PATH + "/undo"].includes(r.path),
        )
        .slice(0, 20)
    : [];
}
async function digest(value: object) {
  const data = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(canonical(value)),
  );
  return Array.from(new Uint8Array(data), (n) =>
    n.toString(16).padStart(2, "0"),
  ).join("");
}
async function verify(
  result: Receipt,
  path: string,
  key: string,
  body?: object,
) {
  const { result_checksum, ...rest } = result;
  if (
    result.batch_correction_schema_version !== 1 ||
    result.operation_key !== key ||
    result.phase !== (path === PATH ? "APPLY" : "UNDO") ||
    (await digest(rest)) !== result_checksum ||
    !Array.isArray(result.results) ||
    result.results.length > 200 ||
    result.success_count !==
      result.results.filter((r) => r.outcome === "SUCCESS").length
  )
    throw new APIError(
      "CORRECTION_RECEIPT_INVALID",
      "回执身份不匹配，请保留原请求查证",
      409,
    );
  if (body && path === PATH) {
    const input = body as Omit<Preview, "eligibility">;
    if (
      canonical(result.command) !== canonical(input.command) ||
      canonical(result.results.map((r) => r.asset_id)) !==
        canonical(input.items.map((r) => r.asset_id))
    )
      throw new APIError(
        "CORRECTION_RECEIPT_INVALID",
        "回执目标不匹配，请保留原请求查证",
        409,
      );
  } else if (
    body &&
    result.original_operation_key !==
      (body as { operation_key: string }).operation_key
  )
    throw new APIError(
      "CORRECTION_RECEIPT_INVALID",
      "撤回回执不属于原操作",
      409,
    );
}

export function BatchCorrectionsPage({
  selectionId,
  onNavigate,
  onError,
  guard,
}: {
  selectionId: string | null;
  onNavigate: (route: string) => void;
  onError: (error: unknown) => void;
  guard: (fn: (() => boolean) | null) => void;
}) {
  const [selection, setSelection] = useState<Selection | null>(null);
  const [concepts, setConcepts] = useState<Concept[]>([]),
    [conceptNext, setConceptNext] = useState<string | null>(null);
  const [sourceState, setSourceState] = useState<SourceState | null>(null);
  const [names, setNames] = useState<Record<string, string>>({});
  const [conceptId, setConceptId] = useState(""),
    [sourceId, setSourceId] = useState("");
  const [rawTargets, setRawTargets] = useState<RawTargets | null>(null);
  const [rawChoice, setRawChoice] = useState(""),
    [rawQuery, setRawQuery] = useState(""),
    [rawBusy, setRawBusy] = useState(false);
  const rawSequence = useRef(0),
    rawContext = useRef("");
  rawContext.current = `${sourceId}:${rawQuery}`;
  const [action, setAction] = useState<Command["action"]>("ADD_CONFIRMED");
  const [preview, setPreview] = useState<Preview | null>(null),
    [receipt, setReceipt] = useState<Receipt | null>(null);
  const [pending, setPending] = useState<Recovery | null>(restored);
  const [history, setHistory] = useState<SavedKey[]>(historyRows);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [message, setMessage] = useState("");
  const [confirmed, setConfirmed] = useState(false),
    [undoConfirmed, setUndoConfirmed] = useState(false);
  const [lookupKey, setLookupKey] = useState("");
  const alive = useRef(true),
    lock = useRef(false),
    sequence = useRef(0);
  const currentSelection = useRef(selectionId);
  currentSelection.current = selectionId;
  const blocked =
    busy || Boolean(pending) || Boolean(sessionStorage.getItem("pvi.pending"));
  function fail(e: unknown) {
    setError(`${(e as APIError).code || "ERROR"} · ${(e as Error).message}`);
    onError(e);
  }
  function remember(result: Receipt, path: string) {
    const rows = [
      { key: result.operation_key, path },
      ...historyRows().filter((r) => r.key !== result.operation_key),
    ].slice(0, 20);
    sessionStorage.setItem(HISTORY, JSON.stringify(rows));
    setHistory(rows);
    setReceipt(result);
    setPending(null);
    setPreview(null);
    setConfirmed(false);
    setUndoConfirmed(false);
    setMessage(
      "操作已保存。纠错事实已记录，检索需等待发布；没有重新运行模型。",
    );
  }
  async function load() {
    const own = ++sequence.current,
      identity = selectionId;
    setError("");
    try {
      const [s, cs, sources, state] = await Promise.all([
        identity
          ? request<Selection>(`/api/asset-selections/${identity}`)
          : Promise.resolve(null),
        request<{ items: Concept[]; next_cursor: string | null }>(
          "/api/tags/concepts?limit=200",
        ),
        request<{ items: { source_id: string; display_name: string }[] }>(
          "/api/tags/model-sources?limit=200",
        ),
        request<SourceState>("/api/tags/source-set-state"),
      ]);
      if (
        own !== sequence.current ||
        identity !== currentSelection.current ||
        !alive.current
      )
        return;
      setSelection(s);
      setConcepts(cs.items);
      setConceptNext(cs.next_cursor);
      setSourceState(state);
      setNames(
        Object.fromEntries(
          sources.items.map((v) => [v.source_id, v.display_name]),
        ),
      );
    } catch (e) {
      if (own === sequence.current && alive.current) {
        setSelection(null);
        fail(e);
      }
    }
  }
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      sequence.current++;
    };
  }, []);
  useEffect(() => {
    setSelection(null);
    setPreview(null);
    setReceipt(null);
    setConfirmed(false);
    setConceptId("");
    setSourceId("");
    setAction("ADD_CONFIRMED");
    void load();
    return () => {
      sequence.current++;
    };
  }, [selectionId]);
  useEffect(() => {
    guard(() => !lock.current && !pending);
    const before = (e: BeforeUnloadEvent) => {
      if (lock.current || pending) e.preventDefault();
    };
    window.addEventListener("beforeunload", before);
    return () => {
      guard(null);
      window.removeEventListener("beforeunload", before);
    };
  }, [guard, pending]);
  async function loadRaw(cursor: string | null = null) {
    const own = ++rawSequence.current,
      context = rawContext.current;
    setRawBusy(true);
    setError("");
    try {
      const result = await request<RawTargets>(
        `${PATH}/targets?source_id=${encodeURIComponent(sourceId)}&q=${encodeURIComponent(rawQuery)}&limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (
        !alive.current ||
        own !== rawSequence.current ||
        context !== rawContext.current
      )
        return;
      setRawTargets((old) =>
        cursor && old
          ? { ...result, items: [...old.items, ...result.items] }
          : result,
      );
    } catch (e) {
      if (
        alive.current &&
        own === rawSequence.current &&
        context === rawContext.current
      ) {
        setRawTargets(null);
        setRawChoice("");
        setPreview(null);
        fail(e);
      }
    } finally {
      if (alive.current && own === rawSequence.current) setRawBusy(false);
    }
  }
  useEffect(() => {
    setRawTargets(null);
    setRawChoice("");
    setPreview(null);
    setConfirmed(false);
    if (sourceId) void loadRaw();
    else setRawBusy(false);
    return () => {
      rawSequence.current++;
    };
  }, [sourceId, rawQuery]);
  function change(fn: () => void) {
    fn();
    setPreview(null);
    setConfirmed(false);
  }
  async function prepare() {
    if (
      !selection ||
      (sourceId ? !rawChoice || !rawTargets : !conceptId) ||
      lock.current
    )
      return;
    const own = ++sequence.current;
    lock.current = true;
    setBusy(true);
    setError("");
    setConfirmed(false);
    setPreview(null);
    const raw = rawTargets?.items.find((item) => item.label_id === rawChoice);
    const command: Command = {
      scope: sourceId ? "SOURCE" : "GLOBAL",
      model_source_id: sourceId || null,
      target_key: sourceId ? raw!.target_key : { concept_id: conceptId },
      action: sourceId ? "SUPPRESS_PREDICTION" : action,
      context_kind: sourceId ? "PUBLISHED" : null,
      expected_profile_id: sourceId ? rawTargets!.profile_id : null,
      expected_source_set_id: sourceId ? rawTargets!.source_set_id : null,
      reason: "",
    };
    try {
      const result = await request<Preview>(PATH + "/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          selection_id: selection.selection_id,
          snapshot_checksum: selection.snapshot_checksum,
          expected_selection_revision: selection.revision,
          command,
        }),
      });
      if (alive.current && own === sequence.current) setPreview(result);
    } catch (e) {
      if (alive.current && own === sequence.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function write(path: string, body: object) {
    if (lock.current) return;
    if (sessionStorage.getItem("pvi.pending") && !pending) {
      setError("其他页面有待确认操作，请先查证。");
      return;
    }
    lock.current = true;
    sequence.current++;
    setBusy(true);
    setError("");
    let operationKey = "";
    try {
      const outcome = await savedOperation<Receipt, Recovery>({
        path,
        body,
        storageKey: BOX,
        metadata: { path, body },
        send: (p, b) =>
          mutate<Receipt>(
            p,
            b,
            (r) => verify(r, p, operationKey, b),
            (intent) => {
              operationKey = intent.idempotency_key;
            },
          ),
        confirmed: (r) => remember(r, path),
        refresh: async () => {},
      });
      if (!alive.current) return;
      if (outcome.state === "UNKNOWN") {
        setPending(outcome.metadata);
        setMessage("提交结果待确认；查证原请求，不新建重复操作。");
      }
      if (outcome.state === "REJECTED") {
        setPending(null);
        setPreview(null);
        setConfirmed(false);
      }
      if (outcome.state !== "SAVED") fail(outcome.error);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function lookup(key: string, path = PATH, resolving = false) {
    if (lock.current || !key) return;
    lock.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await request<{ state: string; result?: Receipt }>(
        "/api/operations/resolve",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ method: "POST", path, idempotency_key: key }),
        },
      );
      if (!alive.current) return;
      if (result.state !== "FOUND" || !result.result) {
        setMessage("尚未查到回执，不代表未提交；保留原请求查证或同键重试。");
        return;
      }
      await verify(
        result.result,
        path,
        key,
        resolving ? pending?.body : undefined,
      );
      if (resolving) {
        const current = stored<{
          path: string;
          idempotency_key: string;
        } | null>("pvi.pending", null);
        if (current?.path !== path || current.idempotency_key !== key)
          throw new APIError(
            "PENDING_OPERATION_CHANGED",
            "待确认操作已变化，保留当前请求",
            409,
          );
        sessionStorage.removeItem("pvi.pending");
        sessionStorage.removeItem(BOX);
      }
      remember(result.result, path);
    } catch (e) {
      if (alive.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  const currentPending = stored<{
    idempotency_key: string;
    path: string;
  } | null>("pvi.pending", null);
  const eligible =
    selection?.state === "READY" &&
    !selection.usage &&
    selection.item_count <= 200;
  return (
    <section aria-label="批量标签纠错工作区">
      <h2>批量标签纠错</h2>
      <p>
        只修改应用内标签事实，不改模型分数或原图。固定选择最多200张；同步提交后不能中途取消，保存后可撤回本次成功项。
      </p>
      {error && <p role="alert">{error}</p>}
      {message && <p role="status">{message}</p>}
      {currentPending && !pending && (
        <p role="alert">其他页面有待确认操作，请返回原页面查证。</p>
      )}
      {pending && (
        <div className="panel">
          <h3>提交结果待确认</h3>
          <p>原请求：{currentPending?.idempotency_key}</p>
          <button
            disabled={busy}
            onClick={() =>
              currentPending &&
              void lookup(
                currentPending.idempotency_key,
                currentPending.path,
                true,
              )
            }
          >
            查证批量纠错
          </button>
          <button
            disabled={busy}
            onClick={() => void write(pending.path, pending.body)}
          >
            重试原批量纠错
          </button>
        </div>
      )}
      {selectionId && (
        <div className="panel">
          <h3>固定目标与操作</h3>
          <p>
            选择状态：{selection?.state || "待读取"} · 固定目标{" "}
            {selection?.item_count ?? "—"} 张
          </p>
          {!eligible && selection && (
            <p role="alert">
              选择需为未消费、未过期的READY快照且不超过200张，请回图库重新选择。
            </p>
          )}
          <button
            disabled={blocked}
            onClick={() => {
              setPreview(null);
              setConfirmed(false);
              void load();
            }}
          >
            刷新纠错配置
          </button>
          <fieldset disabled={blocked || !eligible}>
            <legend>标签与作用范围</legend>
            {!sourceId && (
              <>
                <label>
                  纠错标签
                  <select
                    value={conceptId}
                    onChange={(e) => change(() => setConceptId(e.target.value))}
                  >
                    <option value="">请选择规范标签</option>
                    {concepts.map((c) => (
                      <option key={c.concept_id} value={c.concept_id}>
                        {c.display_name || c.slug}
                      </option>
                    ))}
                  </select>
                </label>
                {conceptNext && (
                  <button
                    onClick={async () => {
                      try {
                        const p = await request<{
                          items: Concept[];
                          next_cursor: string | null;
                        }>(
                          `/api/tags/concepts?limit=200&cursor=${encodeURIComponent(conceptNext)}`,
                        );
                        if (alive.current) {
                          setConcepts((old) => [...old, ...p.items]);
                          setConceptNext(p.next_cursor);
                        }
                      } catch (e) {
                        fail(e);
                      }
                    }}
                  >
                    更多规范标签
                  </button>
                )}
                {!concepts.length && (
                  <p>
                    暂无规范标签，请先在标签管理创建；不把自由文字猜作模型原始标签。
                  </p>
                )}
              </>
            )}
            <label>
              纠错作用范围
              <select
                value={sourceId}
                onChange={(e) => change(() => setSourceId(e.target.value))}
              >
                <option value="">全局用户标签</option>
                {sourceState?.members.map((m) => (
                  <option key={m.source_id} value={m.source_id}>
                    仅 {names[m.source_id] || m.source_id} 来源
                  </option>
                ))}
              </select>
            </label>
            {sourceId ? (
              <>
                <p>仅抑制该来源预测；其他来源及旧命名空间纠错保留。</p>
                <label>
                  查找模型标签
                  <input
                    value={rawQuery}
                    onChange={(e) => change(() => setRawQuery(e.target.value))}
                  />
                </label>
                <label>
                  模型原始标签
                  <select
                    disabled={rawBusy}
                    value={rawChoice}
                    onChange={(e) => change(() => setRawChoice(e.target.value))}
                  >
                    <option value="">请选择该来源的标签</option>
                    {rawTargets?.items.map((r) => (
                      <option key={r.label_id} value={r.label_id}>
                        {r.label} · {r.category}
                      </option>
                    ))}
                  </select>
                </label>
                {rawBusy && <p role="status">正在读取该来源标签…</p>}
                {rawTargets?.next_cursor && (
                  <button
                    disabled={rawBusy}
                    onClick={() => void loadRaw(rawTargets.next_cursor)}
                  >
                    更多模型标签
                  </button>
                )}
              </>
            ) : (
              <label>
                纠错操作
                <select
                  value={action}
                  onChange={(e) =>
                    change(() => setAction(e.target.value as Command["action"]))
                  }
                >
                  <option value="ADD_CONFIRMED">添加确认标签</option>
                  <option value="SUPPRESS_PREDICTION">抑制该标签预测</option>
                </select>
              </label>
            )}
            <button
              disabled={sourceId ? !rawChoice || rawBusy : !conceptId}
              onClick={() => void prepare()}
            >
              预览批量纠错
            </button>
          </fieldset>
          {preview && (
            <div className="panel">
              <h3>确认固定纠错范围</h3>
              <p>
                目标 {preview.items.length} 张 ·{" "}
                {preview.command.scope === "GLOBAL" ? "全局" : "仅所选来源"} ·{" "}
                {preview.command.action === "ADD_CONFIRMED"
                  ? "添加确认标签"
                  : "抑制预测"}
              </p>
              <p>
                当前不可执行{" "}
                {
                  Object.values(preview.eligibility).filter(
                    (v) => !["AVAILABLE", "ORGANIZATION_CHANGED"].includes(v),
                  ).length
                }{" "}
                张；提交时重验资格与各目标版本，冲突只跳过，不覆盖后来编辑。
              </p>
              <label>
                <input
                  type="checkbox"
                  checked={confirmed}
                  disabled={blocked}
                  onChange={(e) => setConfirmed(e.target.checked)}
                />
                确认仅对以上固定目标执行
              </label>
              <button
                disabled={blocked || !confirmed}
                onClick={() => {
                  const { eligibility: _eligibility, ...body } = preview;
                  void write(PATH, body);
                }}
              >
                保存本次批量纠错
              </button>
            </div>
          )}
        </div>
      )}
      {receipt && (
        <div className="panel">
          <h3>{receipt.phase === "APPLY" ? "批量纠错结果" : "批量撤回结果"}</h3>
          <p>操作编号：{receipt.operation_key}</p>
          <p>
            成功 {receipt.success_count} / {receipt.results.length}
            ；其余项目未覆盖。
          </p>
          <p>
            {receipt.rebuild?.job_id
              ? "纠错已保存，检索发布任务已排队。"
              : receipt.rebuild?.reason_code
                ? `纠错已保存，发布受阻：${receipt.rebuild.reason_code}`
                : "没有新增发布任务。"}
          </p>
          <ul>
            {receipt.results.map((r) => (
              <li key={r.asset_id}>
                {r.asset_id} ·{" "}
                {(
                  {
                    SUCCESS: "已保存",
                    SKIPPED: "资格跳过",
                    CONFLICT: "版本冲突",
                    FAILED: "失败",
                  } as Record<string, string>
                )[r.outcome] || r.outcome}{" "}
                {r.reason_code}
              </li>
            ))}
          </ul>
          {receipt.phase === "APPLY" && receipt.success_count > 0 && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={undoConfirmed}
                  disabled={blocked}
                  onChange={(e) => setUndoConfirmed(e.target.checked)}
                />
                确认撤回本次仍为当前版本的成功项
              </label>
              <button
                disabled={blocked || !undoConfirmed}
                onClick={() =>
                  void write(PATH + "/undo", {
                    operation_key: receipt.operation_key,
                    expected_result_checksum: receipt.result_checksum,
                  })
                }
              >
                撤回本次成功项
              </button>
            </>
          )}
          <button disabled={busy} onClick={() => onNavigate("jobs")}>
            查看发布任务
          </button>
        </div>
      )}
      <details open={!selectionId}>
        <summary>恢复已保存的批量纠错</summary>
        <p>
          本标签页保留最近20个操作编号；实际结果与撤回依据由服务器持久回执核验。
        </p>
        {history.map((h) => (
          <button
            key={h.key}
            disabled={blocked}
            onClick={() => void lookup(h.key, h.path)}
          >
            读取操作 {h.key}
          </button>
        ))}
        <label>
          原纠错操作编号
          <input
            value={lookupKey}
            disabled={blocked}
            onChange={(e) => setLookupKey(e.target.value)}
          />
        </label>
        <button
          disabled={blocked || !lookupKey}
          onClick={() => void lookup(lookupKey)}
        >
          查找原纠错回执
        </button>
      </details>
      <button disabled={blocked} onClick={() => onNavigate("library")}>
        返回图库
      </button>
      <button disabled={blocked} onClick={() => onNavigate("tags")}>
        打开标签管理
      </button>
    </section>
  );
}
