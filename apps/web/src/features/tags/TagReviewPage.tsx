import { useEffect, useRef, useState } from "react";
import { APIError, Asset, request, resolvePending } from "../../shared/api";
import { PrivateImage } from "../../shared/PrivateImage";
import { savedOperation } from "../../shared/savedOperation";
import "./TagReview.css";

type Candidate = {
  label_id: string;
  raw_tag: string;
  category: string;
  score: number;
  target_key: Record<string, string>;
  target_revision: number;
  suppression_event_id: string | null;
  suppression_scopes?: string[];
  global_target_revision?: number;
  global_suppression_event_id?: string | null;
};
type Model = {
  profile_id: string;
  model_name: string;
  coverage: string;
  candidates: Candidate[];
  conflicts: string[];
  source_id?: string;
  context_kind?: string;
  expected_source_set_id?: string | null;
};
type View = {
  asset: Asset;
  models: Model[];
  active_profile_id: string | null;
  source_ids?: string[];
  source_set_id?: string | null;
};
type CorrectionEvent = {
  event_id: string;
  scope: string;
  model_source_id: string | null;
  target_key: Record<string, string>;
  action: string;
  target_revision: number;
  can_retract: boolean;
  retract_api: string;
};
type Profile = { profile_id: string; fingerprint: string };
type Feedback = {
  feedback_id: string;
  asset_id: string;
  kind: string;
  message: string;
  profile_ids: string[];
  state: string;
  revision: number;
};
type Operation = {
  focusKey?: string;
  path: string;
  body: Record<string, unknown>;
  asset: string;
  profiles: string[];
  textRequired?: boolean;
};
const BOX = "pvi.review.pending";

export function TagReviewPage({
  assetId,
  onError,
  guard,
}: {
  assetId?: string;
  onError: (e: unknown) => void;
  guard: (fn: (() => boolean) | null) => void;
}) {
  const initial = useRef<Operation | null>(
    (() => {
      const shared = sessionStorage.getItem("pvi.pending");
      if (!shared) return null;
      try {
        const saved = JSON.parse(sessionStorage.getItem(BOX) || "null");
        if (
          saved?.path === JSON.parse(shared).path &&
          typeof saved.asset === "string" &&
          Array.isArray(saved.profiles) &&
          saved.body
        )
          return saved;
      } catch {
        /* Keep the global pending operation protected. */
      }
      return { path: "", body: {}, asset: "", profiles: [] };
    })(),
  );
  const [asset, setAsset] = useState(initial.current?.asset || assetId || "");
  const [selected, setSelected] = useState<string[]>(
    initial.current?.profiles || [],
  );
  const [assets, setAssets] = useState<Asset[]>([]),
    [profiles, setProfiles] = useState<Profile[]>([]),
    [names, setNames] = useState<Record<string, string>>({});
  const [view, setView] = useState<View | null>(null),
    [feedback, setFeedback] = useState<Feedback[]>([]);
  const [kind, setKind] = useState(
      String(initial.current?.body.kind || "MISSING_TAG"),
    ),
    [text, setText] = useState("");
  const [busy, setBusy] = useState(false),
    [ready, setReady] = useState(false),
    [status, setStatus] = useState(""),
    [error, setError] = useState("");
  const [pending, setPending] = useState<Operation | null>(initial.current),
    [details, setDetails] = useState(false);
  const ticket = useRef(0),
    alive = useRef(true),
    writing = useRef(false),
    frozen = useRef<Operation | null>(initial.current);
  const [refresh, setRefresh] = useState(0);
  const reloadButton = useRef<HTMLButtonElement | null>(null);
  function restoreFocus(key?: string) {
    requestAnimationFrame(() => {
      const target = key
        ? document.querySelector<HTMLButtonElement>(
            `[data-correction-focus="${CSS.escape(key)}"]`,
          )
        : null;
      (target || reloadButton.current)?.focus();
    });
  }
  const [sourceEnabled, setSourceEnabled] = useState(false);
  const sourceVersion = useRef(false);
  sourceVersion.current = sourceEnabled;
  const [corrections, setCorrections] = useState<CorrectionEvent[]>([]);
  const dirty = Boolean(text.trim()) || Boolean(pending) || busy;
  useEffect(() => {
    guard(
      () =>
        !dirty ||
        window.confirm(
          "还有未发送内容或待确认操作，确定离开？未发送正文不会跨刷新保存。",
        ),
    );
    const before = (e: BeforeUnloadEvent) => {
      if (dirty) {
        e.preventDefault();
        e.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", before);
    return () => {
      guard(null);
      window.removeEventListener("beforeunload", before);
    };
  }, [dirty, guard]);
  function fail(e: unknown) {
    setError((e as Error).message);
    if (e instanceof APIError && e.status === 401) {
      setView(null);
      setFeedback([]);
      setText("");
      onError(e);
    }
  }
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      ticket.current++;
    };
  }, []);
  useEffect(() => {
    let cancelled = false;
    void Promise.all([
      request<{ items: Asset[]; next_cursor: string | null }>(
        "/api/assets?limit=200",
      ),
      request<{ items: Profile[] }>("/api/tags/prediction-profiles?limit=200"),
      request<{ items: { fingerprint: string; tagger_id: string }[] }>(
        "/api/tags/predictors?limit=200",
      ),
      request<{ features: Record<string, { available: boolean }> }>(
        "/api/capabilities",
      ),
    ])
      .then(([a, p, m, caps]) => {
        if (cancelled) return;
        setAssets(a.items);
        setProfiles(p.items);
        setSourceEnabled(
          Boolean(caps.features?.["taxonomy.source_corrections"]?.available),
        );
        setNames(
          Object.fromEntries(m.items.map((x) => [x.fingerprint, x.tagger_id])),
        );
        setAsset((old) => old || a.items[0]?.asset_id || "");
        setSelected((old) =>
          old.length ? old : p.items.slice(0, 2).map((x) => x.profile_id),
        );
      })
      .catch(fail);
    return () => {
      cancelled = true;
    };
  }, []);
  useEffect(() => {
    const focus = () => {
      if (!writing.current) setRefresh((n) => n + 1);
    };
    window.addEventListener("focus", focus);
    return () => window.removeEventListener("focus", focus);
  }, []);
  async function load() {
    const v2 = sourceVersion.current;
    const current = ++ticket.current;
    setReady(false);
    setView(null);
    setFeedback([]);
    setCorrections([]);
    setError("");
    if (!asset || !selected.length) return;
    try {
      const history: Feedback[] = [];
      let cursor: string | null = null;
      do {
        const p: { items: Feedback[]; next_cursor: string | null } =
          await request(
            `/api/tags/review-feedback?asset_id=${encodeURIComponent(asset)}&limit=200${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
          );
        history.push(...p.items);
        cursor = p.next_cursor;
      } while (cursor && current === ticket.current && alive.current);
      const result = await request<View>(
        `/api/assets/${asset}/tag-review?${selected.map((id) => `profile_id=${encodeURIComponent(id)}`).join("&")}&review_context_version=${v2 ? 2 : 1}`,
      );
      const events: CorrectionEvent[] = [];
      if (v2) {
        let after: string | null = null;
        do {
          const response: {
            items: CorrectionEvent[];
            next_cursor: string | null;
          } = await request(
            `/api/tags/corrections/v2?asset_id=${encodeURIComponent(asset)}&limit=200${after ? `&cursor=${encodeURIComponent(after)}` : ""}`,
          );
          events.push(...response.items);
          after = response.next_cursor;
        } while (after && current === ticket.current && alive.current);
      }
      if (alive.current && current === ticket.current) {
        setView(result);
        setFeedback(history);
        setCorrections(events);
        setReady(true);
        return true;
      }
    } catch (e) {
      if (current === ticket.current && alive.current) fail(e);
    }
    return false;
  }
  useEffect(() => {
    void load();
    return () => {
      ticket.current++;
    };
  }, [asset, selected.join("|"), refresh, sourceEnabled]);
  async function save(operation: Operation) {
    if (writing.current) return;
    if (sessionStorage.getItem("pvi.pending") && !pending) {
      setPending({ path: "", body: {}, asset, profiles: selected });
      setStatus("其他工作台有未确认操作，请先查证；本次尚未发送。");
      return;
    }
    writing.current = true;
    setBusy(true);
    setError("");
    setStatus("保存中…");
    frozen.current = operation;
    const metadata = { ...operation, body: { ...operation.body } };
    if (operation.textRequired) delete metadata.body.message;
    const savedMessage =
      operation.path.endsWith("/retract") || operation.body.action === "RETRACT"
        ? "已撤销"
        : "已保存；不会激活模型或改写图片";
    try {
      const outcome = await savedOperation<unknown, Operation>({
        path: operation.path,
        body: operation.body,
        storageKey: BOX,
        metadata,
        confirmed: () => {
          setPending(null);
          frozen.current = null;
          if (operation.textRequired) setText("");
          setStatus(savedMessage);
        },
        refresh: () => load(),
      });
      if (outcome.state === "REFRESH_FAILED") {
        setStatus(savedMessage + "，但结果刷新失败，请重新读取。");
      } else if (outcome.state === "UNKNOWN") {
        setPending(outcome.metadata);
        setStatus("结果待确认，请查证保存状态或重试原操作。");
      } else if (outcome.state === "REJECTED") {
        setPending(null);
        frozen.current = null;
        setStatus("未保存，请重新读取后重试。");
        setReady(false);
      }
      if (outcome.state !== "SAVED" && alive.current) fail(outcome.error);
      if (outcome.state === "SAVED" || outcome.state === "REFRESH_FAILED")
        restoreFocus(operation.focusKey);
    } finally {
      writing.current = false;
      if (alive.current) setBusy(false);
    }
  }
  const locked = busy || Boolean(pending);
  function correct(candidate: Candidate, model: Model, global = false) {
    const parent = global
      ? candidate.global_suppression_event_id
      : candidate.suppression_event_id;
    if (
      global &&
      !window.confirm(
        parent
          ? "撤销所有模型对此概念的全局抑制；其他来源纠错保持。继续？"
          : "此概念将被所有当前及未来模型抑制，人工确认不受影响。继续？",
      )
    )
      return;
    void save({
      focusKey: model.profile_id + ":" + candidate.label_id,
      path: sourceEnabled
        ? "/api/tags/corrections/v2"
        : "/api/tags/corrections",
      asset,
      profiles: selected,
      body: {
        asset_id: asset,
        target_key: candidate.target_key,
        ...(sourceEnabled
          ? {
              event_format_version: 2,
              scope: global ? "GLOBAL" : "SOURCE",
              model_source_id: global ? null : model.source_id,
              context_kind: model.context_kind,
              expected_profile_id: model.profile_id,
              expected_source_set_id: model.expected_source_set_id,
            }
          : {}),
        expected_target_revision: global
          ? candidate.global_target_revision
          : candidate.target_revision,
        action: parent ? "RETRACT" : "SUPPRESS_PREDICTION",
        ...(parent ? { target_event_id: parent } : {}),
      },
    });
  }
  function changeImage(value: string) {
    if (text.trim() && !window.confirm("切换图片会清除尚未发送的文字，继续？"))
      return;
    setText("");
    setStatus("");
    setAsset(value);
  }
  const common = new Set(
    (view?.models[0]?.candidates || [])
      .filter((a) =>
        view?.models[1]?.candidates.some(
          (b) => b.category === a.category && b.raw_tag === a.raw_tag,
        ),
      )
      .map((a) => a.category + ":" + a.raw_tag),
  );
  return (
    <section aria-label="模型对比与反馈" className="tag-review">
      <h2>看图、对比，只反馈明显问题</h2>
      <p>
        不需要逐项打分。这里只显示达到各模型草案阈值并通过类别、互斥规则的候选，低分词不会默认出现。
      </p>
      <p>
        {!view
          ? "正在读取模型发布状态。"
          : view.source_set_id
            ? `当前已发布 ${view.models.length} 个模型来源，正在对比已发布结果；此页面只保存反馈，不执行发布。`
            : view.models.some(
                  (model) =>
                    model.context_kind === "PUBLISHED" ||
                    model.profile_id === view.active_profile_id,
                )
              ? "所选模型包含当前已发布成员；其余为对比草案，各列状态分别显示。"
              : "当前为草案对比，模型尚未发布到检索。"}
        缺少标签与使用问题仅记录为建议，待后续开发处理。
      </p>
      <p>
        {sourceEnabled
          ? "这个不对：默认仅影响点击的模型来源；撤销后若仍有全局抑制，标签不会恢复。"
          : "旧兼容反馈：概念作用于所有模型，原始标签作用于相同命名空间。"}
      </p>
      <label>
        图片
        <select
          aria-label="对比图片"
          value={asset}
          disabled={locked}
          onChange={(e) => changeImage(e.target.value)}
        >
          {assets.map((a) => (
            <option key={a.asset_id} value={a.asset_id}>
              {a.display_name}
            </option>
          ))}
        </select>
      </label>
      <div className="review-selectors">
        {[0, 1].map((index) => (
          <label key={index}>
            {index === 0 ? "左侧模型" : "右侧模型"}
            <select
              aria-label={index === 0 ? "左侧模型" : "右侧模型"}
              value={selected[index] || ""}
              disabled={locked}
              onChange={(e) => {
                if (
                  text.trim() &&
                  !window.confirm("切换模型会清除未发送的文字，继续？")
                )
                  return;
                setText("");
                setStatus("");
                setSelected((old) =>
                  index === 0
                    ? [e.target.value, ...(old[1] ? [old[1]] : [])]
                    : [old[0], e.target.value].filter(Boolean),
                );
              }}
            >
              {index === 1 && <option value="">不对比</option>}
              {profiles
                .filter((p) => p.profile_id !== selected[1 - index])
                .map((p) => (
                  <option key={p.profile_id} value={p.profile_id}>
                    {names[p.fingerprint] || p.fingerprint.slice(0, 8)} ·{" "}
                    {p.profile_id.slice(0, 8)}
                  </option>
                ))}
            </select>
          </label>
        ))}
      </div>
      {error && <p role="alert">{error}</p>}
      {status && <p role="status">{status}</p>}
      <button ref={reloadButton} disabled={busy} onClick={() => void load()}>
        重新读取结果
      </button>
      {!profiles.length && <p>尚无模型草案，请先在高级工作台登记准备。</p>}
      {!ready && asset && selected.length > 0 && !error && (
        <p>正在读取候选与反馈…</p>
      )}
      {view && (
        <>
          <div className="review-image">
            <PrivateImage
              assetId={view.asset.asset_id}
              alt={view.asset.display_name}
            />
            <strong>{view.asset.display_name}</strong>
          </div>
          <label>
            <input
              type="checkbox"
              checked={details}
              onChange={(e) => setDetails(e.target.checked)}
            />
            显示分数详情（不是正确率）
          </label>
          <div className="review-columns">
            {view.models.map((model) => (
              <article key={model.profile_id} aria-label={model.model_name}>
                <h3>{model.model_name}</h3>
                <small>
                  草案 {model.profile_id.slice(0, 8)} · 未在本页发布
                  {model.source_id &&
                    ` · 来源 ${model.source_id.slice(0, 8)} · ${model.context_kind === "PUBLISHED" ? "当前发布成员" : "对比草案"}`}
                </small>
                {model.coverage !== "READY" ? (
                  <p>
                    结果不可比较：{model.coverage}。未处理或失败不代表没有标签。
                  </p>
                ) : (
                  <>
                    <p>
                      {model.candidates.length} 个候选 ·{" "}
                      {model.conflicts.length} 个互斥冲突
                    </p>
                    {!model.candidates.length && (
                      <p>没有达到当前策略要求的候选，不代表图片没有内容。</p>
                    )}
                    {model.candidates.map((c) => (
                      <div className="review-tag" key={c.label_id}>
                        <div>
                          <strong>{c.raw_tag}</strong>{" "}
                          <small>
                            {c.category}{" "}
                            {common.has(c.category + ":" + c.raw_tag)
                              ? "· 同名候选（不代表同一概念）"
                              : ""}
                          </small>
                          {details && <span> · 分数 {c.score.toFixed(3)}</span>}
                        </div>
                        <button
                          disabled={locked || !ready}
                          data-correction-focus={
                            model.profile_id + ":" + c.label_id
                          }
                          onClick={() => correct(c, model)}
                        >
                          {c.suppression_event_id ? "撤销这个反馈" : "这个不对"}
                          <span className="sr-only">：{c.raw_tag}</span>
                        </button>
                        {c.suppression_event_id && (
                          <small role="status">
                            已保存：这个不对（原始分数保留）
                          </small>
                        )}
                        {sourceEnabled && c.suppression_scopes?.length ? (
                          <small>
                            当前抑制范围：{c.suppression_scopes.join("、")}
                            ；撤销本来源不撤销其他范围。
                          </small>
                        ) : null}
                        {sourceEnabled && c.target_key.concept_id && (
                          <details>
                            <summary>全局概念纠错</summary>
                            <button
                              disabled={locked || !ready}
                              onClick={() => correct(c, model, true)}
                            >
                              {c.global_suppression_event_id
                                ? "撤销全局抑制"
                                : "所有模型都不应提供此概念"}
                            </button>
                          </details>
                        )}
                      </div>
                    ))}
                    {model.conflicts.length > 0 && (
                      <details>
                        <summary>互斥冲突，暂不作为候选</summary>
                        {model.conflicts.join("、")}
                      </details>
                    )}
                  </>
                )}
              </article>
            ))}
          </div>
        </>
      )}
      <div className="panel">
        <h3>还有什么需要改进？</h3>
        <button
          disabled={locked}
          aria-pressed={kind === "MISSING_TAG"}
          onClick={() => setKind("MISSING_TAG")}
        >
          缺少标签
        </button>
        <button
          disabled={locked}
          aria-pressed={kind === "USABILITY"}
          onClick={() => setKind("USABILITY")}
        >
          使用问题
        </button>
        <p>
          {kind === "MISSING_TAG"
            ? "例如：这张图有雨伞，但没有看到对应候选。用中文描述即可，不必建立标准标签。"
            : "例如：图片太小、英文标签看不懂、操作后不知道是否保存。"}
        </p>
        <textarea
          aria-label="反馈内容"
          maxLength={2000}
          value={text}
          disabled={busy || Boolean(pending && !pending.textRequired)}
          onChange={(e) => setText(e.target.value)}
        />
        <p>
          反馈绑定当前图片及所选模型。正文未发送时不会跨刷新保存；保存后可撤销。
        </p>
        <button
          disabled={locked || !ready || !text.trim()}
          onClick={() =>
            void save({
              path: "/api/tags/review-feedback",
              asset,
              profiles: selected,
              textRequired: true,
              body: {
                asset_id: asset,
                profile_ids: selected,
                kind,
                message: text,
                ...(sourceEnabled
                  ? {
                      review_context_version: 2,
                      source_ids: view?.source_ids,
                      source_set_id: view?.source_set_id,
                    }
                  : {}),
              },
            })
          }
        >
          保存反馈
        </button>
      </div>
      {pending && (
        <div role="alert">
          <p>
            保存结果未知。先查证；刷新后若无回执，请重新输入原文再重试。不会自动换一个请求重复保存。
          </p>
          <button
            disabled={busy}
            onClick={() => {
              setBusy(true);
              void resolvePending()
                .then(async (r) => {
                  if (r.state === "FOUND" || r.state === "NONE") {
                    sessionStorage.removeItem(BOX);
                    setPending(null);
                    const originalText = frozen.current?.body.message;
                    if (pending.path && (!text || text === originalText))
                      setText("");
                    frozen.current = null;
                    setStatus(
                      r.state === "FOUND"
                        ? pending.path
                          ? "已查证保存；重新读取记录。"
                          : "已查证其他页面操作；本页未提交新的反馈。"
                        : "没有待查证回执，请核对已保存记录；不代表本次已保存。",
                    );
                    await load();
                    restoreFocus(pending.focusKey);
                  } else setStatus("暂无回执，请用原内容重试。");
                })
                .catch(fail)
                .finally(() => setBusy(false));
            }}
          >
            查证保存状态
          </button>
          <button
            disabled={
              busy ||
              !pending.path ||
              (pending.textRequired &&
                !text.trim() &&
                !frozen.current?.body.message)
            }
            onClick={() => {
              const op = frozen.current || pending;
              void save({
                ...op,
                body: op.textRequired
                  ? { ...op.body, message: text || op.body.message }
                  : op.body,
              });
            }}
          >
            重试原操作
          </button>
        </div>
      )}
      <h3>本图反馈记录</h3>
      {sourceEnabled && (
        <details>
          <summary>纠错历史与撤销（含旧全局记录）</summary>
          {corrections.map((e) => (
            <article className="panel" key={e.event_id}>
              <p>
                {e.scope === "SOURCE"
                  ? `仅来源 ${e.model_source_id?.slice(0, 8)}`
                  : e.scope === "GLOBAL"
                    ? "全局概念纠错"
                    : "旧命名空间纠错"}{" "}
                · {e.target_key.raw_tag || e.target_key.concept_id} ·{" "}
                {e.action === "RETRACT"
                  ? "已撤销事件"
                  : e.action === "ADD_CONFIRMED"
                    ? "人工确认"
                    : "抑制预测"}
              </p>
              {e.can_retract && (
                <button
                  disabled={locked || !ready}
                  onClick={() =>
                    void save({
                      path: e.retract_api,
                      asset,
                      profiles: selected,
                      body: {
                        asset_id: asset,
                        target_key: e.target_key,
                        action: "RETRACT",
                        target_event_id: e.event_id,
                        expected_target_revision: e.target_revision,
                        ...(e.retract_api.endsWith("/v2")
                          ? {
                              event_format_version: 2,
                              scope: e.scope,
                              model_source_id: e.model_source_id,
                            }
                          : {}),
                      },
                    })
                  }
                >
                  撤销这条历史纠错
                </button>
              )}
            </article>
          ))}
        </details>
      )}
      {ready && feedback.length === 0 && <p>暂无文字反馈。</p>}
      {feedback.map((f) => (
        <article className="panel" key={f.feedback_id}>
          <strong>
            {f.kind === "MISSING_TAG" ? "缺少标签" : "使用问题"} ·{" "}
            {f.state === "OPEN" ? "已记录，待处理" : "已撤销"}
          </strong>
          <p>{f.message}</p>
          <small>
            左→右草案：{f.profile_ids.map((id) => id.slice(0, 8)).join("、")}
          </small>
          {f.state === "OPEN" && (
            <button
              disabled={locked || !ready}
              onClick={() =>
                void save({
                  path: `/api/tags/review-feedback/${f.feedback_id}/retract`,
                  body: { expected_revision: f.revision },
                  asset,
                  profiles: selected,
                })
              }
            >
              撤销文字反馈
            </button>
          )}
        </article>
      ))}
    </section>
  );
}
