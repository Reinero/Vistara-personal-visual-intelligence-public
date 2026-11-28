import { useEffect, useRef, useState } from "react";
import { APIError, mutate, request, resolvePending } from "../../shared/api";
import { PrivateImage } from "../../shared/PrivateImage";
import { SealedCollection } from "./SealedCollection";

const P = "/api/evaluation/retrieval-plans";
const OUTBOX = "pvi.sealed.pending";
type Page<T> = { items: T[]; next_cursor: string | null };
type Source = {
  source_id: string;
  source_version: string;
  name: string;
  query_count: number;
  available: boolean;
  reason_code: string | null;
};
type Batch = {
  batch_id: string;
  query_count: number;
  asset_count: number;
  controlled: boolean;
  reserved: boolean;
};
type Candidate = {
  candidate_id: string;
  display_name: string;
  available: boolean;
};
type Plan = {
  plan_id: string;
  state: string;
  revision: number;
  batch_id: string;
  project_id: string | null;
  annotation_available: boolean;
  execution_available: boolean;
  candidate: Candidate;
  baseline: Candidate;
  protocol: {
    k: number;
    min_assets: number;
    max_assets: number;
    min_queries: number;
    min_macro_ndcg: number;
    min_macro_attainable_recall_ratio: number;
  };
};
type Sealed = {
  project_id: string;
  asset_count: number;
  queries: {
    query_version: string;
    text: string;
    language: string;
    category: string;
  }[];
};
type Item = {
  item_id: string;
  asset_id: string;
  ordinal: number;
  available: boolean;
};
type Operation = { path: string; body: object };

export function SealedPlansPage({
  planId,
  navigate,
  guard,
  onError,
  catalogKey,
}: {
  planId: string | null;
  navigate: (path: string) => void;
  guard: (fn: (() => boolean) | null) => void;
  onError: (e: unknown) => void;
  catalogKey: string;
}) {
  const [sources, setSources] = useState<Source[]>([]),
    [batches, setBatches] = useState<Batch[]>([]);
  const [candidates, setCandidates] = useState<Candidate[]>([]),
    [plans, setPlans] = useState<Plan[]>([]);
  const [source, setSource] = useState(""),
    [batch, setBatch] = useState(""),
    [candidate, setCandidate] = useState(""),
    [baseline, setBaseline] = useState("");
  const [sealed, setSealed] = useState<Sealed | null>(null),
    [query, setQuery] = useState("");
  const [items, setItems] = useState<Page<Item>>({
    items: [],
    next_cursor: null,
  });
  const [busy, setBusy] = useState(false),
    [loading, setLoading] = useState(true),
    [message, setMessage] = useState("");
  const [pending, setPending] = useState(!!sessionStorage.getItem(OUTBOX));
  const [confirm, setConfirm] = useState<Plan | null>(null);
  const [collect, setCollect] = useState(false),
    [collectionBusy, setCollectionBusy] = useState(false);
  const collectionLock = useRef(false);
  collectionLock.current = collectionBusy;
  const work = useRef(false),
    reads = useRef(0),
    confirmed = useRef(false),
    generation = useRef(0),
    itemGeneration = useRef(0),
    refreshRef = useRef<() => Promise<void>>(async () => {});
  const selected = plans.find((p) => p.plan_id === planId);
  const locked = busy || pending || collectionBusy;
  useEffect(() => {
    guard(
      () =>
        !work.current &&
        !collectionLock.current &&
        !sessionStorage.getItem("pvi.pending") &&
        !confirm,
    );
    return () => guard(null);
  }, [guard, confirm]);
  function fail(e: unknown) {
    if (
      confirmed.current &&
      e instanceof APIError &&
      (e.status === 0 || e.status >= 500)
    ) {
      e = new APIError(
        e.code,
        "操作已确认，但视图刷新失败；请稍后刷新，无需重新提交。",
        e.status,
      );
    }
    setMessage((e as Error).message);
    onError(e);
    setPending(
      !!sessionStorage.getItem(OUTBOX) &&
        !!sessionStorage.getItem("pvi.pending"),
    );
  }
  async function all<T>(path: string): Promise<T[]> {
    let cursor: string | null = null;
    const values: T[] = [];
    do {
      const result: Page<T> = await request(
        `${path}?limit=200${cursor ? "&cursor=" + encodeURIComponent(cursor) : ""}`,
      );
      values.push(...result.items);
      cursor = result.next_cursor;
    } while (cursor);
    return values;
  }
  async function refresh() {
    const seq = ++generation.current;
    reads.current++;
    try {
      const [s, b, c, p] = await Promise.all([
        request<Page<Source>>("/api/evaluation/retrieval-sources"),
        all<Batch>("/api/evaluation/retrieval-batches"),
        all<Candidate>("/api/evaluation/retrieval-candidates"),
        all<Plan>(P),
      ]);
      const current = p.find((v) => v.plan_id === planId);
      let content: Sealed | null = null;
      if (current?.project_id)
        content = await request<Sealed>(
          `${P}/${current.plan_id}/annotation-project`,
        );
      if (seq !== generation.current) return;
      setSources(s.items);
      setBatches(b);
      setCandidates(c);
      setPlans(p);
      setSealed(content);
      setQuery((old) =>
        content?.queries.some((q) => q.query_version === old)
          ? old
          : content?.queries[0]?.query_version || "",
      );
      setLoading(false);
      if (!sessionStorage.getItem("pvi.pending")) {
        sessionStorage.removeItem(OUTBOX);
        setPending(false);
      }
    } catch (e) {
      if (seq === generation.current) throw e;
    } finally {
      reads.current--;
    }
  }
  refreshRef.current = refresh;
  useEffect(() => {
    setLoading(true);
    setSealed(null);
    setItems({ items: [], next_cursor: null });
    setConfirm(null);
    void refreshRef.current().catch((e) => {
      setLoading(false);
      fail(e);
    });
    return () => {
      generation.current++;
      itemGeneration.current++;
    };
  }, [planId, catalogKey]);
  useEffect(() => {
    const timer = setInterval(() => {
      if (
        !work.current &&
        !reads.current &&
        !sessionStorage.getItem("pvi.pending")
      )
        void refreshRef.current().catch((e) => {
          setSealed(null);
          setItems({ items: [], next_cursor: null });
          fail(e);
        });
    }, 3000);
    return () => clearInterval(timer);
  }, []);
  async function loadItems(cursor: string | null = null) {
    const seq = ++itemGeneration.current;
    if (!planId || !query || !sealed) return;
    const value = await request<Page<Item>>(
      `${P}/${planId}/annotation-project/items?query_version=${query}&limit=12${cursor ? "&cursor=" + encodeURIComponent(cursor) : ""}`,
    );
    if (seq !== itemGeneration.current) return;
    setItems((old) =>
      cursor ? { ...value, items: [...old.items, ...value.items] } : value,
    );
  }
  useEffect(() => {
    setItems({ items: [], next_cursor: null });
    void loadItems().catch(fail);
    return () => {
      itemGeneration.current++;
    };
  }, [planId, query, catalogKey, !!sealed]);
  async function action(op: Operation) {
    if (work.current) return;
    work.current = true;
    confirmed.current = false;
    setBusy(true);
    setMessage("");
    generation.current++;
    try {
      if (!sessionStorage.getItem("pvi.pending"))
        sessionStorage.setItem(OUTBOX, JSON.stringify(op));
      await mutate(op.path, op.body);
      confirmed.current = true;
      sessionStorage.removeItem(OUTBOX);
      setPending(false);
      setConfirm(null);
      await refreshRef.current();
      setMessage("操作已确认");
    } catch (e) {
      setConfirm(null);
      fail(e);
      if ((e as APIError).status === 409)
        await refreshRef.current().catch(fail);
    } finally {
      work.current = false;
      setBusy(false);
    }
  }
  async function recover() {
    if (work.current) return;
    work.current = true;
    setBusy(true);
    try {
      const result = await resolvePending();
      if (result.state === "FOUND" || result.state === "NONE") {
        confirmed.current = true;
        sessionStorage.removeItem(OUTBOX);
        setPending(false);
        setConfirm(null);
        await refreshRef.current();
        setMessage("原操作已确认");
      } else setMessage("暂未查到提交结果，请重试原操作；不会更换幂等键。");
    } catch (e) {
      fail(e);
    } finally {
      work.current = false;
      setBusy(false);
    }
  }
  useEffect(() => {
    if (!confirm) return;
    const previous = document.activeElement as HTMLElement | null;
    const node = document.querySelector<HTMLElement>(".sealed-confirm");
    node?.querySelector<HTMLButtonElement>("button")?.focus();
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !work.current) setConfirm(null);
      if (e.key === "Tab") {
        const buttons = Array.from(
          node?.querySelectorAll<HTMLButtonElement>("button:not(:disabled)") ||
            [],
        );
        if (e.shiftKey && document.activeElement === buttons[0]) {
          e.preventDefault();
          buttons.at(-1)?.focus();
        } else if (!e.shiftKey && document.activeElement === buttons.at(-1)) {
          e.preventDefault();
          buttons[0]?.focus();
        }
      }
    };
    document.addEventListener("keydown", key);
    return () => {
      document.removeEventListener("keydown", key);
      previous?.focus();
    };
  }, [confirm]);
  return (
    <section className="sealed-plans">
      <p>
        封存计划与受控登记 ·
        计划绑定的采集、快照与报告工作区。封存执行需配置开启并显式确认永久消费。
      </p>
      {message && <p role="status">{message}</p>}
      {pending && (
        <div className="panel">
          <p>上次操作结果未确认，先查证或重试。</p>
          <button disabled={busy} onClick={() => void recover()}>
            查证封存操作
          </button>
          <button
            disabled={busy}
            onClick={() => {
              const saved = sessionStorage.getItem(OUTBOX);
              if (saved) void action(JSON.parse(saved));
            }}
          >
            重试原封存操作
          </button>
        </div>
      )}
      {loading ? (
        <p role="status">正在核验计划与用途…</p>
      ) : (
        <>
          <div className="panel">
            <h2>登记测试批</h2>
            {!sources.length && (
              <p>
                没有已核验的服务端来源。先由管理员登记新材料及历史用途；不能把旧排名中的
                test 查询直接当作未曝光材料。
              </p>
            )}
            <label>
              受控来源
              <select
                aria-label="受控来源"
                value={source}
                disabled={locked}
                onChange={(e) => setSource(e.target.value)}
              >
                <option value="">请选择来源</option>
                {sources.map((s) => (
                  <option
                    key={s.source_id}
                    value={s.source_id}
                    disabled={!s.available}
                  >
                    {s.name} · {s.query_count} 条查询
                    {s.reason_code ? ` · ${s.reason_code}` : ""}
                  </option>
                ))}
              </select>
            </label>
            <button
              disabled={
                locked ||
                !sources.some((s) => s.source_id === source && s.available)
              }
              onClick={() => {
                const s = sources.find((v) => v.source_id === source)!;
                void action({
                  path: "/api/evaluation/retrieval-batches",
                  body: {
                    source_id: s.source_id,
                    source_version: s.source_version,
                  },
                });
              }}
            >
              登记测试批
            </button>
          </div>
          <div className="panel">
            <h2>创建封存计划</h2>
            <label>
              测试批
              <select
                aria-label="测试批"
                value={batch}
                disabled={locked}
                onChange={(e) => setBatch(e.target.value)}
              >
                <option value="">请选择测试批</option>
                {batches
                  .filter((b) => b.controlled)
                  .map((b) => (
                    <option
                      key={b.batch_id}
                      value={b.batch_id}
                      disabled={b.reserved}
                    >
                      {b.batch_id.slice(0, 8)} · {b.asset_count} 图 /{" "}
                      {b.query_count} 查询{b.reserved ? " · 已预约" : ""}
                    </option>
                  ))}
              </select>
            </label>
            <label>
              候选模型
              <select
                aria-label="候选模型"
                value={candidate}
                disabled={locked}
                onChange={(e) => setCandidate(e.target.value)}
              >
                <option value="">请选择候选</option>
                {candidates.map((c) => (
                  <option
                    key={c.candidate_id}
                    value={c.candidate_id}
                    disabled={!c.available}
                  >
                    {c.display_name} · {c.candidate_id.slice(0, 8)}
                  </option>
                ))}
              </select>
            </label>
            <label>
              基线模型
              <select
                aria-label="基线模型"
                value={baseline}
                disabled={locked}
                onChange={(e) => setBaseline(e.target.value)}
              >
                <option value="">请选择基线</option>
                {candidates.map((c) => (
                  <option
                    key={c.candidate_id}
                    value={c.candidate_id}
                    disabled={!c.available}
                  >
                    {c.display_name} · {c.candidate_id.slice(0, 8)}
                  </option>
                ))}
              </select>
            </label>
            <button
              disabled={
                locked ||
                !batch ||
                !candidate ||
                !baseline ||
                candidate === baseline
              }
              onClick={() =>
                void action({
                  path: P,
                  body: {
                    batch_id: batch,
                    candidate_id: candidate,
                    baseline_id: baseline,
                  },
                })
              }
            >
              创建计划
            </button>
          </div>
          <div className="panel">
            <h2>已有计划</h2>
            {!plans.length && <p>尚无封存计划。</p>}
            {plans.map((p) => (
              <div key={p.plan_id} className="sealed-plan-row">
                <span>
                  {p.plan_id.slice(0, 8)} ·{" "}
                  {(
                    {
                      DRAFT: "草案",
                      LOCKED: "已锁定",
                      RUNNING: "执行中",
                      COMPLETED: "执行完成",
                      FAILED: "执行未完成",
                    } as Record<string, string>
                  )[p.state] || p.state}{" "}
                  · 候选 {p.candidate.display_name}/
                  {p.candidate.candidate_id.slice(0, 8)} · 基线{" "}
                  {p.baseline.display_name}/
                  {p.baseline.candidate_id.slice(0, 8)}
                </span>
                <small>
                  固定协议：{p.protocol.min_assets}–{p.protocol.max_assets}{" "}
                  图，至少 {p.protocol.min_queries} 条封存查询；nDCG@
                  {p.protocol.k} ≥ {p.protocol.min_macro_ndcg}，可达召回比 ≥{" "}
                  {p.protocol.min_macro_attainable_recall_ratio}
                  。小池仅试流程，不构成发布证据。
                </small>
                {p.state === "DRAFT" ? (
                  <button
                    disabled={locked}
                    onClick={() =>
                      void action({
                        path: `${P}/${p.plan_id}/lock`,
                        body: { expected_revision: p.revision },
                      })
                    }
                  >
                    锁定候选与协议
                  </button>
                ) : p.project_id ? (
                  <button
                    disabled={locked}
                    onClick={() => navigate(`sealed/${p.plan_id}`)}
                  >
                    进入封存工作区
                  </button>
                ) : (
                  <button
                    disabled={locked || !p.annotation_available}
                    onClick={() => setConfirm(p)}
                  >
                    预约并开放只读工作区
                  </button>
                )}
                <span>
                  {p.execution_available
                    ? "发布证据请核对报告及有效性"
                    : "正式 Gate 未运行"}
                </span>
              </div>
            ))}
          </div>
          {selected && sealed && (
            <div className="panel">
              <h2>封存只读工作区</h2>
              <p>
                用途：TEST · 固定池 {sealed.asset_count}{" "}
                张。材料已永久归属本计划，不可转回开发用途。
              </p>
              <label>
                封存查询
                <select
                  aria-label="封存查询"
                  value={query}
                  onChange={(e) => {
                    itemGeneration.current++;
                    setItems({ items: [], next_cursor: null });
                    setQuery(e.target.value);
                  }}
                >
                  {sealed.queries.map((q) => (
                    <option key={q.query_version} value={q.query_version}>
                      {q.language} · {q.text}
                    </option>
                  ))}
                </select>
              </label>
              <p>此处只读浏览不产生判断，可从下方进入计划作用域人工采集。</p>
              <div className="sealed-assets">
                {items.items.map((i) => (
                  <figure key={`${catalogKey}/${i.item_id}`}>
                    {i.available ? (
                      <PrivateImage
                        assetId={i.asset_id}
                        alt={`封存池图片 ${i.ordinal + 1}`}
                      />
                    ) : (
                      <p>素材暂不可用</p>
                    )}
                    <figcaption>图片 {i.ordinal + 1} · 未判断</figcaption>
                  </figure>
                ))}
              </div>
              {items.next_cursor && (
                <button
                  disabled={busy}
                  onClick={() => void loadItems(items.next_cursor).catch(fail)}
                >
                  加载更多封存图片
                </button>
              )}
              {!selected.execution_available && (
                <button disabled>封存评测执行尚未开放</button>
              )}
              <button disabled={locked} onClick={() => setCollect(!collect)}>
                {collect ? "收起人工采集" : "进入计划人工采集"}
              </button>
            </div>
          )}
          {selected && sealed && collect && (
            <SealedCollection
              key={selected.plan_id}
              planId={selected.plan_id}
              catalogKey={catalogKey}
              onBusyChange={setCollectionBusy}
              onResumePlan={(id) =>
                navigate(`sealed/${encodeURIComponent(id)}`)
              }
              onError={onError}
            />
          )}
        </>
      )}
      {confirm && (
        <div className="modal-backdrop">
          <div
            className="panel sealed-confirm"
            role="dialog"
            aria-modal="true"
            aria-labelledby="sealed-confirm-title"
          >
            <h2 id="sealed-confirm-title">确认永久预约测试材料</h2>
            <p>
              候选、基线和协议已锁定。开放后，本批查询及同意图不能用于其他计划或开发调参；关闭页面不会释放预约。当前不执行评测。
            </p>
            <button disabled={busy} onClick={() => setConfirm(null)}>
              暂不开放
            </button>
            <button
              disabled={locked}
              onClick={() =>
                void action({
                  path: `${P}/${confirm.plan_id}/annotation-project`,
                  body: {
                    expected_revision: confirm.revision,
                    confirm_reservation: true,
                  },
                })
              }
            >
              确认预约并开放
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
