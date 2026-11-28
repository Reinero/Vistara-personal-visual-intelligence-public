import { useEffect, useRef, useState } from "react";
import { APIError, request, resolvePending } from "../../shared/api";
import { savedOperation } from "../../shared/savedOperation";

type Facts = {
  asset_id: string;
  revision: number;
  event_id: string | null;
  favorite: boolean;
  note: string;
};
type Operation = {
  asset: string;
  path: string;
  body: { expected_revision: number; favorite?: boolean; event_id?: string };
  textRequired: boolean;
};
const BOX = "pvi.organization.pending";
export function pendingOrganizationAsset(): string | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(BOX) || "null"),
      pending = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    if (
      !saved ||
      typeof saved.asset !== "string" ||
      saved.path !== pending?.path ||
      pending?.method !== "POST"
    )
      return null;
    const expected = `/api/assets/${saved.asset}/organization${saved.textRequired ? "" : "/undo"}`;
    return saved.path === expected ? saved.asset : null;
  } catch {
    return null;
  }
}
export function OrganizationPanel({
  assetId,
  onError,
  onSaved,
  guard,
}: {
  assetId: string;
  onError: (e: unknown) => void;
  onSaved: () => void;
  guard: (fn: (() => boolean) | null) => void;
}) {
  const [facts, setFacts] = useState<Facts | null>(null),
    [favorite, setFavorite] = useState(false),
    [note, setNote] = useState("");
  const [pending, setPending] = useState<Operation | null>(() =>
    pendingOrganizationAsset() === assetId
      ? JSON.parse(sessionStorage.getItem(BOX)!)
      : null,
  );
  const [busy, setBusy] = useState(false),
    [ready, setReady] = useState(false),
    [message, setMessage] = useState(""),
    [error, setError] = useState("");
  const sequence = useRef(0),
    alive = useRef(true),
    lock = useRef(false),
    frozen = useRef<object | null>(null);
  const dirty = Boolean(
    facts && (favorite !== facts.favorite || note !== facts.note),
  );
  const state = useRef({ dirty, pending });
  state.current = { dirty, pending };
  const status = useRef<HTMLParagraphElement>(null);
  function fail(e: unknown) {
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setError(`${(e as APIError).code || "ERROR"} · ${(e as Error).message}`);
    onError(e);
  }
  async function load(recover = Boolean(pending), acknowledged = false) {
    const own = ++sequence.current;
    setReady(false);
    try {
      const result = await request<Facts>(
        `/api/assets/${assetId}/organization`,
      );
      if (own !== sequence.current || !alive.current) return;
      if (result.asset_id !== assetId)
        throw new APIError(
          "ORGANIZATION_CONTEXT_MISMATCH",
          "整理结果与当前图片不一致，请刷新",
          409,
        );
      setFacts(result);
      setFavorite(
        recover ? (pending?.body.favorite ?? result.favorite) : result.favorite,
      );
      setNote(recover && pending?.textRequired ? "" : result.note);
      setReady(true);
      setError("");
    } catch (e) {
      if (own === sequence.current && alive.current) {
        if (acknowledged)
          setMessage("操作已保存，但当前状态读取失败；请刷新，勿重复提交。");
        fail(e);
      }
    }
  }
  useEffect(() => {
    alive.current = true;
    void load();
    return () => {
      alive.current = false;
      sequence.current++;
    };
  }, [assetId]);
  useEffect(() => {
    guard(() => {
      if (lock.current || state.current.pending) {
        setMessage("请先查证收藏备注操作，再切换图片。");
        return false;
      }
      return (
        !state.current.dirty ||
        window.confirm("备注或收藏尚未保存，放弃草稿并离开？")
      );
    });
    const before = (e: BeforeUnloadEvent) => {
      if (state.current.dirty || state.current.pending || lock.current)
        e.preventDefault();
    };
    window.addEventListener("beforeunload", before);
    return () => {
      guard(null);
      window.removeEventListener("beforeunload", before);
    };
  }, [guard]);
  function confirmed(result: Facts) {
    if (result.asset_id !== assetId)
      throw new APIError(
        "ORGANIZATION_CONTEXT_MISMATCH",
        "回执与当前图片不一致，请刷新",
        409,
      );
    sequence.current++;
    setFacts(result);
    setFavorite(result.favorite);
    setNote(result.note);
    setPending(null);
    setReady(true);
    setError("");
    setMessage("收藏和备注已保存。");
    onSaved();
  }
  async function write(undo = false) {
    if (lock.current || (!facts && !pending)) return;
    if (sessionStorage.getItem("pvi.pending") && !pending) {
      setMessage("其他页面有待确认操作，请先恢复。");
      return;
    }
    const op: Operation = pending || {
      asset: assetId,
      path: `/api/assets/${assetId}/organization${undo ? "/undo" : ""}`,
      body: undo
        ? { expected_revision: facts!.revision, event_id: facts!.event_id! }
        : { expected_revision: facts!.revision, favorite },
      textRequired: !undo,
    };
    const body = op.textRequired ? { ...op.body, note } : op.body;
    if (!pending) frozen.current = body;
    lock.current = true;
    setBusy(true);
    setError("");
    sequence.current++;
    try {
      const outcome = await savedOperation<Facts, Operation>({
        path: op.path,
        body: pending && frozen.current ? frozen.current : body,
        storageKey: BOX,
        metadata: op,
        confirmed,
        refresh: async () => {
          await load(false, true);
        },
      });
      if (!alive.current) return;
      if (outcome.state === "UNKNOWN") {
        setPending(outcome.metadata);
        setMessage("提交结果待确认，请查证或以原备注重试。");
      } else if (outcome.state === "REJECTED") {
        setPending(null);
        setReady(false);
        setMessage("未保存，草稿保留；请刷新最新版本后核对再保存。");
      } else if (outcome.state === "REFRESH_FAILED")
        setMessage("已保存，但后续显示失败，请查证状态。");
      if (outcome.state !== "SAVED") fail(outcome.error);
    } finally {
      lock.current = false;
      if (alive.current) {
        setBusy(false);
        requestAnimationFrame(() => status.current?.focus());
      }
    }
  }
  async function resolve() {
    if (lock.current) return;
    lock.current = true;
    sequence.current++;
    setBusy(true);
    try {
      const result = (await resolvePending()) as {
        state: string;
        result?: Facts;
      };
      if (!alive.current) return;
      if (result.state === "FOUND" && result.result) {
        sessionStorage.removeItem(BOX);
        confirmed(result.result);
        await load(false, true);
      } else
        setMessage("没有查到回执不代表未保存。请重填原备注并用原请求重试。");
    } catch (e) {
      if (alive.current) fail(e);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  return (
    <section className="panel" aria-label="收藏与备注">
      <h3>收藏与备注</h3>
      <p>同内容副本共享；仅保存应用事实，不修改原图、不训练偏好。</p>
      {message && (
        <p role="status" tabIndex={-1} ref={status}>
          {message}
        </p>
      )}
      {error && <p role="alert">{error}</p>}
      {!facts && !error && <p>正在读取收藏备注…</p>}
      <label>
        <input
          type="checkbox"
          checked={favorite}
          disabled={!ready || busy || Boolean(pending)}
          onChange={(e) => setFavorite(e.target.checked)}
        />
        收藏此图片
      </label>
      <label>
        图片备注
        <textarea
          aria-label="图片备注"
          maxLength={4000}
          value={note}
          disabled={
            busy ||
            (!facts && !pending) ||
            Boolean(pending && !pending.textRequired)
          }
          onChange={(e) => setNote(e.target.value)}
        />
      </label>
      <p>
        {note.length}/4000；未发送正文不跨刷新保存。
        {dirty ? "有未保存修改。" : ""}
      </p>
      <button
        disabled={!ready || busy || Boolean(pending) || !dirty}
        onClick={() => void write()}
      >
        保存收藏与备注
      </button>
      <button
        disabled={
          !ready || busy || Boolean(pending) || dirty || !facts?.event_id
        }
        onClick={() => void write(true)}
      >
        撤销上次整理修改
      </button>
      <button
        disabled={busy || Boolean(pending)}
        onClick={() => {
          if (!dirty || window.confirm("刷新会放弃当前草稿，继续？"))
            void load();
        }}
      >
        刷新收藏备注
      </button>
      {pending && (
        <div>
          <button disabled={busy} onClick={() => void resolve()}>
            查证收藏备注操作
          </button>
          <button disabled={busy} onClick={() => void write()}>
            重试原整理操作
          </button>
        </div>
      )}
    </section>
  );
}
