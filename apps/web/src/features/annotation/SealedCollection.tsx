import { useEffect, useRef, useState } from "react";
import { APIError, mutate, request, resolvePending } from "../../shared/api";
import { PrivateImage } from "../../shared/PrivateImage";
import { SealedExecutionPanel } from "./SealedExecutionPanel";

const OUTBOX = "pvi.sealed.collection.pending";
const previousSession = sessionStorage.getItem("pvi.sealed.collection.view");
const viewSession = crypto.randomUUID();
const issueTypes: Record<string, string> = {
  OTHER: "其他",
  QUERY_AMBIGUOUS: "查询有歧义",
  TRANSLATION_MISMATCH: "翻译不一致",
  QUERY_NOT_USEFUL: "查询不适用",
  IMAGE_PROBLEM: "图片问题",
};
const issueStates: Record<string, string> = {
  OPEN: "待处理",
  RESOLVED: "已解决",
  DISMISSED: "已忽略",
};
const eventKinds: Record<string, string> = {
  GRADE: "评分",
  SKIP: "跳过",
  CORRECT: "修正",
  RETRACT: "撤销",
};
type Item = {
  item_id: string;
  query_version: string;
  asset_id: string;
  ordinal: number;
  revision: number;
  state: string;
  grade: number | null;
  availability: string;
  current_effective_event_id: string | null;
};
type Query = {
  query_version: string;
  text: string;
  human_confirmed: boolean;
  confirmation_revision: number;
};
type Issue = {
  issue_id: string;
  type: string;
  description: string;
  state: string;
  revision: number;
  query_resolution: string | null;
  comments: { text: string }[];
};
type Overview = {
  project: {
    annotation_revision: number;
    stopped: boolean;
    progress: {
      total: number;
      graded: number;
      skipped: number;
      unjudged: number;
    };
  };
  queries: Query[];
  issues: Issue[];
  snapshots: { snapshot_id: string; validity: string; checksum?: string }[];
  blockers: string[];
};
type Operation = {
  path: string;
  body: Record<string, unknown>;
  redacted: string[];
};
type History = {
  event_id: string;
  kind: string;
  grade: number | null;
  created_at: string;
};

export function SealedCollection({
  planId,
  catalogKey,
  onBusyChange,
  onResumePlan,
  onError,
}: {
  planId: string;
  catalogKey: string;
  onBusyChange: (busy: boolean) => void;
  onResumePlan: (planId: string) => void;
  onError: (e: unknown) => void;
}) {
  const root = `/api/evaluation/retrieval-plans/${planId}/collection`;
  const [overview, setOverview] = useState<Overview | null>(null),
    [queryId, setQueryId] = useState("");
  const [items, setItems] = useState<Item[]>([]),
    [item, setItem] = useState<Item | null>(null);
  const [readyKey, setReadyKey] = useState<string | null>(null),
    [loading, setLoading] = useState(true),
    [busy, setBusy] = useState(false),
    [message, setMessage] = useState("");
  const [pending, setPending] = useState<Operation | null>(() =>
    JSON.parse(sessionStorage.getItem(OUTBOX) || "null"),
  );
  const [retryText, setRetryText] = useState("");
  const [history, setHistory] = useState<History[] | null>(null);
  const [issueHistory, setIssueHistory] = useState<string[]>([]);
  const [executionBusy, setExecutionBusy] = useState(false);
  const [draft, setDraft] = useState<{
    issue_id: string;
    item: Item;
    type: string;
    description: string;
    skip: boolean;
  } | null>(null);
  const [review, setReview] = useState<{
    issue: Issue;
    action: string;
    resolution: string;
    semantic: string;
    comment: boolean;
  } | null>(null);
  const work = useRef(false),
    seq = useRef(0),
    polling = useRef(false),
    alive = useRef(true);
  const current = useRef<Item | null>(null),
    desired = useRef<string | null>(null),
    refreshRef = useRef<() => Promise<void>>(async () => {});
  current.current = item;
  const previewKey = `${catalogKey}/${queryId}/${item?.asset_id || ""}`;
  const preview = useRef(previewKey);
  preview.current = previewKey;
  const ready = !!item && readyKey === previewKey;
  const q = overview?.queries.find((v) => v.query_version === queryId);
  const locked =
    busy || loading || !!pending || !!desired.current || executionBusy;
  const canGrade =
    !locked &&
    !draft &&
    !review &&
    !overview?.project.stopped &&
    q?.human_confirmed &&
    item &&
    ready &&
    item.availability === "AVAILABLE";
  useEffect(() => {
    onBusyChange(
      busy || loading || !!draft || !!review || !!pending || executionBusy,
    );
  }, [busy, loading, draft, review, pending, executionBusy, onBusyChange]);
  useEffect(
    () => () => {
      alive.current = false;
      seq.current++;
      onBusyChange(false);
    },
    [onBusyChange],
  );

  async function readItems(qid: string) {
    let cursor: string | null = null;
    const values: Item[] = [];
    do {
      const page: { items: Item[]; next_cursor: string | null } = await request(
        `${root}/items?query_version=${qid}&limit=200${cursor ? "&cursor=" + encodeURIComponent(cursor) : ""}`,
      );
      values.push(...page.items);
      cursor = page.next_cursor;
    } while (cursor);
    return values;
  }
  function failed(e: unknown) {
    if (!alive.current) return;
    if (
      desired.current &&
      e instanceof APIError &&
      (e.status === 0 || e.status >= 500)
    )
      e = new APIError(
        e.code,
        "操作已保存，但刷新失败；正在重试读取，无需重复提交。",
        e.status,
      );
    setMessage((e as Error).message);
    onError(e);
    setPending(
      sessionStorage.getItem("pvi.pending")
        ? JSON.parse(sessionStorage.getItem(OUTBOX) || "null")
        : null,
    );
    if (
      e instanceof APIError &&
      [
        "TEST_MATERIAL_EXPOSED",
        "TEST_SOURCE_CHANGED",
        "PLAN_INVALID",
        "CAPABILITY_DISABLED",
      ].includes(e.code)
    ) {
      seq.current++;
      current.current = null;
      desired.current = null;
      setRetryText("");
      setItem(null);
      setOverview(null);
      setItems([]);
      setDraft(null);
      setReview(null);
      setHistory(null);
      setIssueHistory([]);
    }
  }
  async function refresh(target?: string, init = false) {
    const generation = ++seq.current;
    const data = await request<Overview>(root);
    let id = target || desired.current || current.current?.item_id;
    const ownPosition = init
      ? await request<{ item_id: string } | null>(
          `${root}/position?view_session_id=${viewSession}`,
        )
      : null;
    if (init && !id) {
      const anchor = previousSession
        ? `?view_session_id=${encodeURIComponent(previousSession)}`
        : "";
      const position = await request<{ item_id: string } | null>(
        root + "/position" + anchor,
      );
      id = ownPosition?.item_id || position?.item_id;
    }
    const selected = id ? await request<Item>(`${root}/items/${id}`) : null;
    const qid = selected?.query_version || data.queries[0]?.query_version;
    const list = qid ? await readItems(qid) : [];
    if (!alive.current || generation !== seq.current) return;
    current.current = selected || list[0] || null;
    if (
      init &&
      !ownPosition &&
      current.current &&
      !sessionStorage.getItem("pvi.pending")
    ) {
      await write(root + "/position", {
        item_id: current.current.item_id,
        view_session_id: viewSession,
        expected_position_revision: 0,
      });
      if (!alive.current || generation !== seq.current) return;
    }
    if (desired.current) setMessage("已恢复读取已保存的位置");
    desired.current = null;
    setOverview(data);
    setQueryId(qid || "");
    setItems(list);
    setItem(current.current);
    if (!sessionStorage.getItem("pvi.pending")) {
      sessionStorage.removeItem(OUTBOX);
      setPending(null);
    }
  }
  refreshRef.current = () => refresh();
  useEffect(() => {
    setLoading(true);
    setItem(null);
    setOverview(null);
    setItems([]);
    setReadyKey(null);
    setHistory(null);
    setIssueHistory([]);
    polling.current = true;
    void refresh(undefined, true)
      .catch(failed)
      .finally(() => {
        polling.current = false;
        if (alive.current) setLoading(false);
      });
    return () => {
      seq.current++;
    };
  }, [planId, catalogKey]);
  useEffect(() => {
    const timer = setInterval(() => {
      if (
        work.current ||
        polling.current ||
        draft ||
        review ||
        sessionStorage.getItem("pvi.pending")
      )
        return;
      polling.current = true;
      void refreshRef
        .current()
        .catch(failed)
        .finally(() => {
          polling.current = false;
        });
    }, 3000);
    return () => clearInterval(timer);
  }, [draft, review]);

  async function write(
    path: string,
    body: Record<string, unknown>,
    redacted: string[] = [],
  ) {
    if (redacted.length && typeof body[redacted[0]] === "string")
      setRetryText(body[redacted[0]] as string);
    if (!sessionStorage.getItem("pvi.pending"))
      sessionStorage.setItem(
        OUTBOX,
        JSON.stringify({
          path,
          body: Object.fromEntries(
            Object.entries(body).filter(([k]) => !redacted.includes(k)),
          ),
          redacted,
        }),
      );
    const result = await mutate(path, body);
    if (typeof body.view_session_id === "string")
      sessionStorage.setItem(
        "pvi.sealed.collection.view",
        body.view_session_id,
      );
    sessionStorage.removeItem(OUTBOX);
    setPending(null);
    setRetryText("");
    return result;
  }
  async function action(
    fn: () => Promise<unknown>,
    target?: () => string | undefined,
  ) {
    if (work.current) return;
    work.current = true;
    setBusy(true);
    setMessage("");
    seq.current++;
    let confirmed = false;
    try {
      await fn();
      confirmed = true;
      desired.current = target?.() || desired.current;
      setDraft(null);
      setReview(null);
      setHistory(null);
      setIssueHistory([]);
      await refreshRef.current();
      setMessage("采集操作已保存");
    } catch (e) {
      if (
        confirmed &&
        e instanceof APIError &&
        (e.status === 0 || e.status >= 500)
      )
        setMessage("操作已保存，但刷新失败；请刷新读取，不要重复提交。");
      else failed(e);
      if (e instanceof APIError && e.status === 409)
        await refreshRef.current().catch(failed);
    } finally {
      work.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function choose(id: string) {
    if (locked || draft || review || work.current) return;
    await action(
      async () => {
        const position = await request<{ revision: number } | null>(
          `${root}/position?view_session_id=${viewSession}`,
        );
        await write(root + "/position", {
          item_id: id,
          view_session_id: viewSession,
          expected_position_revision: position?.revision || 0,
        });
      },
      () => id,
    );
  }
  async function inspect<T>(path: string, accept: (items: T[]) => void) {
    if (work.current) return;
    work.current = true;
    setBusy(true);
    const generation = ++seq.current;
    try {
      const values: T[] = [];
      let cursor: string | null = null;
      do {
        const page: { items: T[]; next_cursor: string | null } = await request(
          `${path}?limit=200${cursor ? "&cursor=" + encodeURIComponent(cursor) : ""}`,
        );
        values.push(...page.items);
        cursor = page.next_cursor;
      } while (cursor && generation === seq.current);
      if (alive.current && generation === seq.current) accept(values);
    } catch (e) {
      if (generation === seq.current) failed(e);
    } finally {
      work.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function score(value: number | null) {
    if (!item) return;
    const body = {
      expected_item_revision: item.revision,
      view_session_id: viewSession,
      decision: value === null ? "SKIP" : "GRADE",
      grade: value,
      skip_reason: value === null ? "UNCERTAIN" : null,
      preview_kind: value === null ? "NONE" : "THUMBNAIL",
    };
    const path = item.current_effective_event_id
      ? `${root}/events/${item.current_effective_event_id}/correct`
      : `${root}/items/${item.item_id}/judgments`;
    await action(() => write(path, body));
  }
  function confirm(decision: string) {
    if (!q) return;
    void action(() =>
      write(`${root}/queries/${q.query_version}/confirm`, {
        expected_confirmation_revision: q.confirmation_revision,
        decision,
      }),
    );
  }
  return (
    <section className="sealed-collection panel" aria-label="封存人工采集">
      <h2>计划作用域人工采集</h2>
      <p>
        确认冻结查询语义后评分。保存保留当前图片，可用“下一张”继续；封存评测须在下方单独确认。
      </p>
      {message && <p role="status">{message}</p>}
      {pending && (
        <div className="panel">
          <p>存在未确认采集操作。请查证或使用原输入、原幂等键重试。</p>
          <button
            disabled={busy}
            onClick={() =>
              void action(async () => {
                const result = await resolvePending();
                if (!["FOUND", "NONE"].includes(result.state))
                  throw new Error("未查到回执，请重试原操作");
                sessionStorage.removeItem(OUTBOX);
                setPending(null);
              })
            }
          >
            查证采集操作
          </button>
          {!!pending.redacted.length && (
            <label>
              重新填写原说明（不会持久保存）
              <textarea
                value={retryText}
                onChange={(e) => setRetryText(e.target.value)}
              />
            </label>
          )}
          <button
            disabled={busy || (!!pending.redacted.length && !retryText.trim())}
            onClick={() =>
              void action(() =>
                write(
                  pending.path,
                  {
                    ...pending.body,
                    ...Object.fromEntries(
                      pending.redacted.map((k) => [k, retryText.trim()]),
                    ),
                  },
                  pending.redacted,
                ),
              )
            }
          >
            重试原采集操作
          </button>
        </div>
      )}
      {overview && (
        <>
          <p>
            固定分母 {overview.project.progress.total} · 已评分{" "}
            {overview.project.progress.graded} · 跳过{" "}
            {overview.project.progress.skipped} · 未判断{" "}
            {overview.project.progress.unjudged}
          </p>
          {overview.project.stopped && (
            <p role="alert">
              计划语义已失效，必须另备新材料；关闭问题不能恢复评分，既有预约不会释放。
            </p>
          )}
          <label>
            采集查询
            <select
              aria-label="采集查询"
              value={queryId}
              disabled={locked || !!draft || !!review}
              onChange={(e) => {
                const qid = e.target.value;
                let next: string | undefined;
                void action(
                  async () => {
                    const list = await readItems(qid);
                    if (list[0]) {
                      const pos = await request<{ revision: number } | null>(
                        `${root}/position?view_session_id=${viewSession}`,
                      );
                      await write(root + "/position", {
                        item_id: list[0].item_id,
                        view_session_id: viewSession,
                        expected_position_revision: pos?.revision || 0,
                      });
                      next = list[0].item_id;
                    }
                  },
                  () => next,
                );
              }}
            >
              {overview.queries.map((v) => (
                <option key={v.query_version} value={v.query_version}>
                  {v.text} · {v.human_confirmed ? "已人工确认" : "待人工确认"}
                </option>
              ))}
            </select>
          </label>
          <button
            disabled={locked || !!draft || !!review || overview.project.stopped}
            onClick={() => confirm(q?.human_confirmed ? "RETRACT" : "CONFIRM")}
          >
            {q?.human_confirmed ? "撤销查询确认" : "确认冻结查询语义"}
          </button>
          {item && (
            <>
              <div className="sealed-scoring-image">
                <PrivateImage
                  key={previewKey}
                  assetId={item.asset_id}
                  alt={`采集图片 ${item.ordinal + 1}`}
                  onReady={(value) => {
                    if (preview.current === previewKey)
                      setReadyKey(value ? previewKey : null);
                  }}
                />
              </div>
              <p>
                图片 {item.ordinal + 1} ·{" "}
                {item.state === "GRADED"
                  ? `已保存 ${item.grade} 分`
                  : item.state === "SKIPPED"
                    ? "已跳过（不是0分）"
                    : "未判断"}
              </p>
              {[0, 1, 2].map((value) => (
                <button
                  key={value}
                  disabled={!canGrade}
                  onClick={() => void score(value)}
                >
                  {item.current_effective_event_id ? "修正为" : "评分"} {value}
                </button>
              ))}
              <button
                disabled={
                  locked ||
                  !!draft ||
                  !!review ||
                  !q?.human_confirmed ||
                  overview.project.stopped
                }
                onClick={() => void score(null)}
              >
                跳过不确定
              </button>
              <button
                disabled={
                  locked ||
                  !!draft ||
                  !!review ||
                  !q?.human_confirmed ||
                  overview.project.stopped ||
                  !item.current_effective_event_id
                }
                onClick={() =>
                  void action(() =>
                    write(
                      `${root}/events/${item.current_effective_event_id}/retract`,
                      {
                        expected_item_revision: item.revision,
                        view_session_id: viewSession,
                      },
                    ),
                  )
                }
              >
                撤销当前判断
              </button>
              <button
                disabled={locked || !!draft || !!review}
                onClick={() =>
                  void inspect<History>(
                    `${root}/items/${item.item_id}/history`,
                    setHistory,
                  )
                }
              >
                查看判断历史
              </button>
              <button
                disabled={
                  locked ||
                  !!draft ||
                  !!review ||
                  items.findIndex((v) => v.item_id === item.item_id) <= 0
                }
                onClick={() =>
                  void choose(
                    items[
                      items.findIndex((v) => v.item_id === item.item_id) - 1
                    ].item_id,
                  )
                }
              >
                上一张
              </button>
              <button
                disabled={
                  locked ||
                  !!draft ||
                  !!review ||
                  items.findIndex((v) => v.item_id === item.item_id) >=
                    items.length - 1
                }
                onClick={() =>
                  void choose(
                    items[
                      items.findIndex((v) => v.item_id === item.item_id) + 1
                    ].item_id,
                  )
                }
              >
                下一张
              </button>
              <button
                disabled={locked || !!draft || !!review}
                onClick={() =>
                  setDraft({
                    issue_id: crypto.randomUUID(),
                    item: { ...item },
                    type: "OTHER",
                    description: "",
                    skip: false,
                  })
                }
              >
                反馈当前项问题
              </button>
            </>
          )}
          {history && (
            <ol aria-label="判断历史">
              {history.map((h) => (
                <li key={h.event_id}>
                  {eventKinds[h.kind] || h.kind} · {h.grade ?? "—"} ·{" "}
                  {h.created_at}
                </li>
              ))}
            </ol>
          )}
          {draft && (
            <fieldset disabled={locked}>
              <legend>固定绑定的问题反馈</legend>
              <p>图片 {draft.item.ordinal + 1}，提交期间不会切换对象。</p>
              <label>
                问题类型
                <select
                  value={draft.type}
                  onChange={(e) => setDraft({ ...draft, type: e.target.value })}
                >
                  {[
                    "OTHER",
                    "QUERY_AMBIGUOUS",
                    "TRANSLATION_MISMATCH",
                    "QUERY_NOT_USEFUL",
                    "IMAGE_PROBLEM",
                  ].map((v) => (
                    <option key={v} value={v}>
                      {issueTypes[v]}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                问题说明
                <textarea
                  maxLength={2000}
                  value={draft.description}
                  onChange={(e) =>
                    setDraft({ ...draft, description: e.target.value })
                  }
                />
              </label>
              <label>
                <input
                  type="checkbox"
                  disabled={
                    !draft.skip &&
                    (draft.item.state !== "UNJUDGED" ||
                      !q?.human_confirmed ||
                      overview.project.stopped)
                  }
                  checked={draft.skip}
                  onChange={(e) =>
                    setDraft({ ...draft, skip: e.target.checked })
                  }
                />
                同时跳过当前未判断项
              </label>
              <button
                disabled={locked || !draft.description.trim()}
                onClick={() =>
                  void action(() =>
                    write(
                      root + "/issues",
                      {
                        issue_id: draft.issue_id,
                        type: draft.type,
                        description: draft.description.trim(),
                        query_version: draft.item.query_version,
                        asset_id: draft.item.asset_id,
                        ...(draft.skip
                          ? {
                              skip: {
                                item_id: draft.item.item_id,
                                expected_item_revision: draft.item.revision,
                              },
                            }
                          : {}),
                      },
                      ["description"],
                    ),
                  )
                }
              >
                提交采集反馈
              </button>
              <button disabled={busy} onClick={() => setDraft(null)}>
                取消反馈
              </button>
            </fieldset>
          )}
          <h3>问题闭环</h3>
          {overview.issues.map((v) => (
            <div key={v.issue_id} className="panel">
              <p>
                {issueTypes[v.type] || v.type} ·{" "}
                {issueStates[v.state] || v.state} · {v.description}
              </p>
              {v.comments.map((comment, i) => (
                <p key={i}>{comment.text}</p>
              ))}
              <button
                disabled={locked || !!draft || !!review}
                onClick={() =>
                  setReview({
                    issue: v,
                    action: "RESOLVE",
                    resolution: "",
                    semantic: "CONFIRM_ORIGINAL",
                    comment: false,
                  })
                }
              >
                处理问题
              </button>
              <button
                disabled={locked || !!draft || !!review}
                onClick={() =>
                  setReview({
                    issue: v,
                    action: "RESOLVE",
                    resolution: "",
                    semantic: "CONFIRM_ORIGINAL",
                    comment: true,
                  })
                }
              >
                补充说明
              </button>
              <button
                disabled={locked || !!draft || !!review}
                onClick={() =>
                  void inspect<{ data: Record<string, unknown> }>(
                    `${root}/issues/${v.issue_id}/history`,
                    (rows) =>
                      setIssueHistory(
                        rows.map(
                          (h) =>
                            `${h.data.action} · ${h.data.resolution || h.data.text || h.data.description || ""}`,
                        ),
                      ),
                  )
                }
              >
                查看处理历史
              </button>
            </div>
          ))}
          {review && (
            <fieldset disabled={locked}>
              <legend>
                {review.comment ? "补充问题说明" : "处理采集问题"}
              </legend>
              {!review.comment && (
                <>
                  <label>
                    处理方式
                    <select
                      value={review.action}
                      onChange={(e) =>
                        setReview({ ...review, action: e.target.value })
                      }
                    >
                      <option value="RESOLVE">解决</option>
                      <option value="DISMISS">忽略</option>
                      <option value="REOPEN">重开</option>
                    </select>
                  </label>
                  {[
                    "QUERY_AMBIGUOUS",
                    "TRANSLATION_MISMATCH",
                    "QUERY_NOT_USEFUL",
                  ].includes(review.issue.type) && (
                    <label>
                      语义结论
                      <select
                        value={review.semantic}
                        onChange={(e) =>
                          setReview({ ...review, semantic: e.target.value })
                        }
                      >
                        <option value="CONFIRM_ORIGINAL">确认原语义</option>
                        <option value="REQUIRES_NEW_VERSION">
                          语义必须改变（永久停止此计划采集）
                        </option>
                      </select>
                    </label>
                  )}
                </>
              )}
              <label>
                处理说明
                <textarea
                  maxLength={2000}
                  value={review.resolution}
                  onChange={(e) =>
                    setReview({ ...review, resolution: e.target.value })
                  }
                />
              </label>
              <button
                disabled={locked || !review.resolution.trim()}
                onClick={() =>
                  void action(() =>
                    write(
                      `${root}/issues/${review.issue.issue_id}/${review.comment ? "comments" : "review"}`,
                      {
                        expected_issue_revision: review.issue.revision,
                        ...(review.comment
                          ? { text: review.resolution.trim() }
                          : {
                              action: review.action,
                              resolution: review.resolution.trim(),
                              ...([
                                "QUERY_AMBIGUOUS",
                                "TRANSLATION_MISMATCH",
                                "QUERY_NOT_USEFUL",
                              ].includes(review.issue.type)
                                ? {
                                    query_resolution:
                                      review.action === "REOPEN"
                                        ? null
                                        : review.semantic,
                                  }
                                : {}),
                            }),
                      },
                      [review.comment ? "text" : "resolution"],
                    ),
                  )
                }
              >
                保存处理
              </button>
              <button disabled={busy} onClick={() => setReview(null)}>
                取消处理
              </button>
            </fieldset>
          )}
          {!!issueHistory.length && (
            <ol aria-label="问题处理历史">
              {issueHistory.map((v, i) => (
                <li key={i}>{v}</li>
              ))}
            </ol>
          )}
          <h3>不可变 TEST 快照</h3>
          <p>
            固定池完整评分、全部查询确认且没有阻塞问题后可冻结。快照不等于评测已执行。
          </p>
          <button
            disabled={
              locked ||
              !!draft ||
              !!review ||
              overview.project.stopped ||
              overview.project.progress.graded !==
                overview.project.progress.total ||
              overview.queries.some((v) => !v.human_confirmed) ||
              !!overview.blockers.length
            }
            onClick={() =>
              void action(() =>
                write(root + "/snapshots", {
                  expected_annotation_revision:
                    overview.project.annotation_revision,
                }),
              )
            }
          >
            冻结封存采集快照
          </button>
          <SealedExecutionPanel
            planId={planId}
            snapshots={overview.snapshots}
            queries={overview.queries}
            externalBusy={
              busy ||
              loading ||
              !!draft ||
              !!review ||
              !!pending ||
              !!desired.current
            }
            onBusyChange={setExecutionBusy}
            onResumePlan={onResumePlan}
            onError={onError}
          />
          {overview.snapshots.map((s) => (
            <p key={s.snapshot_id}>
              {s.snapshot_id.slice(0, 8)} ·{" "}
              {s.validity === "CURRENT"
                ? "当前证据"
                : s.validity === "STALE"
                  ? "证据已过期"
                  : "工件无效"}{" "}
              · Gate 未运行
            </p>
          ))}
        </>
      )}
    </section>
  );
}
