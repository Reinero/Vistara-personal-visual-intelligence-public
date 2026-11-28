import { useEffect, useRef, useState } from "react";
import { APIError, mutate, request, resolvePending } from "../../shared/api";

type Metrics = {
  macro: Record<string, number | null>;
  no_relevant_queries: string[];
  queries: {
    query_id: string;
    ndcg: number;
    recall: number;
    attainable_recall_ratio: number;
    mrr: number;
  }[];
};
type Report = {
  execution_id: string;
  snapshot_id: string;
  job_id: string;
  state: string;
  validity: string;
  release_gate: string;
  checksum: string | null;
  error: { code: string } | null;
  result: null | {
    protocol: { k: number };
    candidate_manifests: { candidate_id: string; display_name: string }[];
    models: Record<
      string,
      { overall: Metrics; groups: Record<string, Record<string, Metrics>> }
    >;
    delta: Record<string, number | null>;
    release_gate: string;
    previous_execution_id: string | null;
    revision_reason: string;
    warnings: Record<string, Record<string, string[]>>;
  };
};
type Overview = {
  enabled: boolean;
  plan_revision: number;
  plan_state: string;
  consumption: string;
  reports: Report[];
};
type Pending = {
  path: string;
  body: Record<string, unknown>;
  redacted: boolean;
};
const BOX = "pvi.sealed.execution.pending";
const stages: Record<string, string> = {
  QUEUED: "排队中",
  RUNNING: "执行中",
  SUCCEEDED: "完成",
  FAILED: "失败",
  CANCELLED: "已取消",
};
const gates: Record<string, string> = {
  NOT_RUN: "未形成当前发布证据",
  PASS: "通过冻结门槛",
  FAIL: "未通过冻结门槛",
  INSUFFICIENT_EVIDENCE: "证据不足",
};

export function SealedExecutionPanel({
  planId,
  snapshots,
  queries,
  externalBusy,
  onBusyChange,
  onResumePlan,
  onError,
}: {
  planId: string;
  snapshots: { snapshot_id: string; validity: string }[];
  queries: { query_version: string; text: string }[];
  externalBusy: boolean;
  onBusyChange: (value: boolean) => void;
  onResumePlan: (planId: string) => void;
  onError: (e: unknown) => void;
}) {
  const base = `/api/evaluation/retrieval-plans/${planId}`;
  const [data, setData] = useState<Overview | null>(null),
    [snapshot, setSnapshot] = useState("");
  const [reason, setReason] = useState(""),
    [message, setMessage] = useState(""),
    [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<Pending | null>(() =>
    sessionStorage.getItem("pvi.pending")
      ? JSON.parse(sessionStorage.getItem(BOX) || "null")
      : null,
  );
  const [confirmation, setConfirmation] = useState<Record<
    string,
    unknown
  > | null>(null);
  const working = useRef(false),
    reading = useRef(false),
    epoch = useRef(0),
    alive = useRef(true);
  const latest = data?.reports.at(-1);
  const pendingPlan = pending?.path.match(
    /^\/api\/evaluation\/retrieval-plans\/([^/]+)\//,
  )?.[1];
  const foreignPending = !!pending && pendingPlan !== planId;
  const active = data?.reports.some((r) =>
    ["RUNNING", "QUEUED"].includes(r.state),
  );
  useEffect(() => {
    onBusyChange(busy || !!pending || !!confirmation || !!reason.trim());
  }, [busy, pending, confirmation, reason, onBusyChange]);
  useEffect(
    () => () => {
      alive.current = false;
      epoch.current++;
      onBusyChange(false);
    },
    [onBusyChange],
  );
  useEffect(() => {
    setSnapshot((old) =>
      snapshots.some((s) => s.snapshot_id === old && s.validity === "CURRENT")
        ? old
        : snapshots.filter((s) => s.validity === "CURRENT").at(-1)
            ?.snapshot_id || "",
    );
  }, [snapshots]);
  async function refresh() {
    const ticket = ++epoch.current;
    reading.current = true;
    try {
      const value = await request<Overview>(base + "/execution");
      if (alive.current && epoch.current === ticket) setData(value);
    } catch (e) {
      if (alive.current && epoch.current === ticket) throw e;
    } finally {
      reading.current = false;
    }
  }
  function fail(e: unknown) {
    if (!alive.current) return;
    if (
      e instanceof APIError &&
      (e.status === 401 ||
        [
          "TEST_MATERIAL_EXPOSED",
          "TEST_SOURCE_CHANGED",
          "PLAN_INVALID",
          "CAPABILITY_DISABLED",
        ].includes(e.code))
    ) {
      epoch.current++;
      setData(null);
      setReason("");
      setConfirmation(null);
    }
    setMessage((e as Error).message);
    onError(e);
  }
  useEffect(() => {
    void refresh().catch(fail);
    const timer = setInterval(() => {
      if (
        !working.current &&
        !reading.current &&
        !sessionStorage.getItem("pvi.pending")
      )
        void refresh().catch((e) => {
          setData(null);
          fail(e);
        });
    }, 2000);
    return () => clearInterval(timer);
  }, [planId]);
  async function perform(
    path: string,
    body: Record<string, unknown>,
    redacted = false,
  ) {
    if (working.current) return;
    working.current = true;
    setBusy(true);
    setMessage("");
    epoch.current++;
    let confirmed = false;
    try {
      if (!sessionStorage.getItem("pvi.pending"))
        sessionStorage.setItem(
          BOX,
          JSON.stringify({
            path,
            body: redacted ? { ...body, revision_reason: undefined } : body,
            redacted,
          }),
        );
      await mutate(path, body);
      confirmed = true;
      sessionStorage.removeItem(BOX);
      setPending(null);
      setConfirmation(null);
      setReason("");
      await refresh();
      setMessage("执行操作已确认");
    } catch (e) {
      setConfirmation(null);
      if (!sessionStorage.getItem("pvi.pending"))
        sessionStorage.removeItem(BOX);
      setPending(
        sessionStorage.getItem("pvi.pending")
          ? JSON.parse(sessionStorage.getItem(BOX) || "null")
          : null,
      );
      if (
        confirmed &&
        e instanceof APIError &&
        (e.status === 0 || e.status >= 500)
      )
        setMessage("操作已确认，状态刷新失败；请稍后重新读取。");
      else fail(e);
      if ((e as APIError).status === 409) await refresh().catch(fail);
    } finally {
      working.current = false;
      if (alive.current) setBusy(false);
    }
  }
  const number = (v: number | null) => (v === null ? "无定义" : v.toFixed(4));
  const reports = data?.reports.map((r) => {
    const snapshotValidity = snapshots.find(
      (s) => s.snapshot_id === r.snapshot_id,
    )?.validity;
    const validity =
      r.validity === "INVALID" ||
      !snapshotValidity ||
      snapshotValidity === "INVALID"
        ? "INVALID"
        : r.validity === "STALE" || snapshotValidity === "STALE"
          ? "STALE"
          : "CURRENT";
    return {
      ...r,
      validity,
      release_gate: validity === "CURRENT" ? r.release_gate : "NOT_RUN",
    };
  });
  return (
    <section className="panel sealed-execution" aria-label="封存执行与报告">
      <h3>封存执行与报告</h3>
      <p>
        {data?.consumption === "CONSUMED"
          ? "本批已消费：失败、取消和修订均不会释放；只能在此冻结计划中恢复。"
          : "本批已预约。提交执行即永久消费，排队后取消也不回收。"}
      </p>
      {message && <p role="status">{message}</p>}
      {foreignPending && (
        <p role="alert">
          未确认执行属于另一计划，不能在当前计划中恢复。
          {pendingPlan && (
            <button onClick={() => onResumePlan(pendingPlan)}>
              返回原计划查证
            </button>
          )}
        </p>
      )}
      {pending && !foreignPending && (
        <div>
          <p>上次执行操作结果未确认，请保留原输入查证或重试。</p>
          <button
            disabled={busy || externalBusy}
            onClick={() => {
              if (working.current) return;
              working.current = true;
              setBusy(true);
              void resolvePending()
                .then(async (r) => {
                  if (["FOUND", "NONE"].includes(r.state)) {
                    sessionStorage.removeItem(BOX);
                    setPending(null);
                    await refresh();
                    setMessage("原执行操作已确认");
                  } else setMessage("尚无回执，请用原输入重试。");
                })
                .catch(fail)
                .finally(() => {
                  working.current = false;
                  setBusy(false);
                });
            }}
          >
            查证执行操作
          </button>
          {pending.redacted && (
            <label>
              重新填写原修订原因
              <textarea
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
          )}
          <button
            disabled={
              busy || externalBusy || (pending.redacted && !reason.trim())
            }
            onClick={() =>
              void perform(
                pending.path,
                {
                  ...pending.body,
                  ...(pending.redacted
                    ? { revision_reason: reason.trim() }
                    : {}),
                },
                pending.redacted,
              )
            }
          >
            重试原执行操作
          </button>
        </div>
      )}
      {data && !data.enabled && (
        <p>封存执行开关关闭；可继续人工采集和查看既有授权报告。</p>
      )}
      {data?.enabled && (
        <>
          {!!reason && !pending && !confirmation && (
            <button
              disabled={busy || externalBusy}
              onClick={() => setReason("")}
            >
              放弃修订草稿
            </button>
          )}
          <label>
            执行快照
            <select
              aria-label="执行快照"
              value={snapshot}
              disabled={busy || !!pending || externalBusy || !!confirmation}
              onChange={(e) => setSnapshot(e.target.value)}
            >
              <option value="">请选择当前快照</option>
              {snapshots
                .filter((s) => s.validity === "CURRENT")
                .map((s) => (
                  <option key={s.snapshot_id} value={s.snapshot_id}>
                    {s.snapshot_id.slice(0, 8)}
                  </option>
                ))}
            </select>
          </label>
          {!!latest && (
            <label>
              审计修订原因
              <textarea
                maxLength={2000}
                value={reason}
                disabled={busy || !!pending || externalBusy || !!confirmation}
                onChange={(e) => setReason(e.target.value)}
              />
            </label>
          )}
          <button
            disabled={
              busy ||
              !!pending ||
              externalBusy ||
              !!active ||
              !snapshot ||
              !snapshots.some(
                (s) => s.snapshot_id === snapshot && s.validity === "CURRENT",
              ) ||
              !!confirmation ||
              latest?.snapshot_id === snapshot ||
              (!!latest &&
                snapshots.find((s) => s.snapshot_id === latest.snapshot_id)
                  ?.validity !== "STALE") ||
              (!!latest && !reason.trim())
            }
            onClick={() =>
              setConfirmation({
                snapshot_id: snapshot,
                expected_plan_revision: data.plan_revision,
                confirm_consumption: true,
                ...(latest
                  ? {
                      previous_execution_id: latest.execution_id,
                      revision_reason: reason.trim(),
                    }
                  : {}),
              })
            }
          >
            提交封存评测
          </button>
        </>
      )}
      {confirmation && (
        <fieldset>
          <legend>确认永久消费及固定输入</legend>
          <p>
            快照 {String(confirmation.snapshot_id).slice(0, 8)}{" "}
            {confirmation.revision_reason
              ? `· 修订：${String(confirmation.revision_reason)}`
              : "· 首次执行"}
          </p>
          <p>
            只比较锁定的候选与基线。取消或失败不释放材料，不更换候选；这不会切换图库活动索引。
          </p>
          <button disabled={busy} onClick={() => setConfirmation(null)}>
            暂不执行
          </button>
          <button
            disabled={busy || externalBusy}
            onClick={() =>
              void perform(
                base + "/run",
                confirmation,
                !!confirmation.revision_reason,
              )
            }
          >
            确认消费并执行
          </button>
        </fieldset>
      )}
      {reports?.map((r) => (
        <article className="panel" key={r.execution_id}>
          <h4>
            {stages[r.state] || r.state} ·{" "}
            {r.validity === "STALE"
              ? "证据已过期"
              : r.validity === "INVALID"
                ? "工件无效"
                : "当前输入"}
          </h4>
          <p>
            {gates[r.release_gate] || r.release_gate} · 执行{" "}
            {r.execution_id.slice(0, 8)}
          </p>
          {r.error && (
            <p role="status">
              {r.error.code}；消费保留，请检查原因后在原计划恢复。
            </p>
          )}
          {data?.enabled &&
            ["FAILED", "CANCELLED"].includes(r.state) &&
            r.validity === "CURRENT" &&
            r.execution_id === latest?.execution_id && (
              <button
                disabled={busy || !!pending || externalBusy}
                onClick={() =>
                  void perform(
                    `${base}/execution-runs/${r.execution_id}/retry`,
                    { expected_job_id: r.job_id },
                  )
                }
              >
                恢复同输入执行
              </button>
            )}
          {["RUNNING", "QUEUED"].includes(r.state) && (
            <button
              disabled={busy || !!pending || externalBusy}
              onClick={() =>
                void perform(
                  `${base}/execution-runs/${r.execution_id}/cancel`,
                  { expected_job_id: r.job_id },
                )
              }
            >
              取消执行（不释放消费）
            </button>
          )}
          {r.result && (
            <>
              {r.result.previous_execution_id && (
                <p>
                  同计划审计修订：{r.result.revision_reason}
                  。不是新的独立测试批。
                </p>
              )}
              {r.validity !== "CURRENT" && (
                <p>下列是保留的历史结果，不得作为当前发布依据。</p>
              )}
              {Object.entries(r.result.models).map(([cid, model]) => (
                <div key={cid}>
                  <h5>
                    {cid === r.result?.candidate_manifests[0].candidate_id
                      ? "候选"
                      : "基线"}{" "}
                    {
                      r.result?.candidate_manifests.find(
                        (c) => c.candidate_id === cid,
                      )?.display_name
                    }{" "}
                    · {cid.slice(0, 8)}
                  </h5>
                  <table>
                    <thead>
                      <tr>
                        <th>nDCG@{r.result?.protocol.k}</th>
                        <th>Recall@{r.result?.protocol.k}</th>
                        <th>可达召回比</th>
                        <th>MRR</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr>
                        {[
                          "ndcg",
                          "recall",
                          "attainable_recall_ratio",
                          "mrr",
                        ].map((k) => (
                          <td key={k}>{number(model.overall.macro[k])}</td>
                        ))}
                      </tr>
                    </tbody>
                  </table>
                  <p>
                    无相关图查询：{model.overall.no_relevant_queries.length}
                    （单列，不当作0加入均值）
                  </p>
                  <details>
                    <summary>逐查询与语言/类别结果</summary>
                    <ul>
                      {model.overall.queries.map((q) => (
                        <li key={q.query_id}>
                          {queries.find((v) => v.query_version === q.query_id)
                            ?.text || q.query_id.slice(0, 8)}{" "}
                          · nDCG {number(q.ndcg)} · Recall {number(q.recall)} ·
                          可达召回 {number(q.attainable_recall_ratio)} · MRR{" "}
                          {number(q.mrr)}
                        </li>
                      ))}
                    </ul>
                    {Object.entries(model.groups).map(([dimension, values]) => (
                      <div key={dimension}>
                        {Object.entries(values).map(([key, metrics]) => (
                          <p key={key}>
                            {dimension === "language" ? "语言" : "类别"} {key} ·
                            nDCG {number(metrics.macro.ndcg)} · Recall{" "}
                            {number(metrics.macro.recall)}
                          </p>
                        ))}
                      </div>
                    ))}
                  </details>
                </div>
              ))}
              <p>
                候选减基线：nDCG {number(r.result.delta.ndcg)} · 可达召回比{" "}
                {number(r.result.delta.attainable_recall_ratio)}
              </p>
              {Object.values(r.result.warnings).some((v) =>
                Object.values(v).some((w) => w.length),
              ) && <p>部分查询存在截断等警告，请核对冻结输入。</p>}
            </>
          )}
        </article>
      ))}
    </section>
  );
}
