import { useEffect, useRef, useState } from "react";
import {
  APIError,
  Library,
  request,
  resolvePending,
} from "../../shared/api";
import { LibraryScope } from "../../shared/LibraryScope";
import { SourceState } from "../../shared/SourceScope";
import { savedOperation } from "../../shared/savedOperation";

type Source = {
  source_id: string;
  display_name: string;
  state: string;
  revision: number;
};
type Profile = {
  profile_id: string;
  model_source_id: string;
  fingerprint: string;
  vocabulary_version: string;
  policy: { thresholds: Record<string, number> };
};
type Definition = {
  source_set_id: string;
  definition: {
    members: { source_id: string; profile_id: string }[];
    conflict_groups: string[][];
  };
};
type Preview = {
  selection_id: string;
  activation_revision: number;
  expected_projection_id: string | null;
  coverage: {
    total_assets: number;
    total_pairs: number;
    ready_pairs: number;
    all_sources_ready: number;
    any_source_ready: number;
    conflict_count: number;
    sources: ({ source_id: string } & Record<string, number | string>)[];
  };
};
type Operation = { path: string; body: object };
type Job = {
  job_id: string;
  state: string;
  checkpoint: { projection_id?: string; source_set_id?: string };
  error?: { code: string } | null;
};
const BOX = "pvi.sources.pending";
async function all<T>(path: string): Promise<T[]> {
  let cursor: string | null = null;
  const items: T[] = [];
  do {
    const page: { items: T[]; next_cursor: string | null } = await request(
      path +
        `?limit=200${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
    );
    items.push(...page.items);
    cursor = page.next_cursor;
  } while (cursor);
  return items;
}
export function SourceManagement({
  libraries,
  onError,
  guard,
}: {
  libraries: Library[];
  onError: (e: unknown) => void;
  guard: (fn: (() => boolean) | null) => void;
}) {
  const [sources, setSources] = useState<Source[]>([]),
    [profiles, setProfiles] = useState<Profile[]>([]),
    [sets, setSets] = useState<Definition[]>([]);
  const [state, setState] = useState<SourceState | null>(null),
    [chosen, setChosen] = useState<Record<string, string>>({}),
    [target, setTarget] = useState("");
  const [scope, setScope] = useState<string[]>([]),
    [preview, setPreview] = useState<Preview | null>(null),
    [partial, setPartial] = useState(false);
  const [groups, setGroups] = useState<string[][]>([]),
    [groupDraft, setGroupDraft] = useState<string[]>([]),
    [concepts, setConcepts] = useState<
      { concept_id: string; display_name: string }[]
    >([]);
  const [busy, setBusy] = useState(false),
    [message, setMessage] = useState(""),
    [error, setError] = useState("");
  const [pending, setPending] = useState<Operation | null>(() => {
    try {
      const p = JSON.parse(sessionStorage.getItem(BOX) || "null");
      const shared = JSON.parse(
        sessionStorage.getItem("pvi.pending") || "null",
      );
      return p?.path === shared?.path ? p : null;
    } catch {
      return null;
    }
  });
  const [job, setJob] = useState<Job | null>(null),
    [group, setGroup] = useState<{
      group_id: string;
      state: string;
      progress: {
        total_pairs: number;
        succeeded_pairs: number;
        failed_pairs: number;
        pending_pairs: number;
      };
    } | null>(null);
  const lock = useRef(false),
    ticket = useRef(0);
  const [readable, setReadable] = useState(false);
  const statusFocus = useRef<HTMLParagraphElement | null>(null);
  const unsettled = busy || Boolean(pending);
  const locked = unsettled || !readable;
  function fail(e: unknown) {
    setError((e as Error).message);
    if (e instanceof APIError && e.status === 401) {
      setState(null);
      setSources([]);
      onError(e);
    }
  }
  async function refresh() {
    const t = ++ticket.current;
    try {
      const [s, p, d, a, c] = await Promise.all([
        all<Source>("/api/tags/model-sources"),
        all<Profile>("/api/tags/prediction-profiles"),
        all<Definition>("/api/tags/source-sets"),
        request<SourceState>("/api/tags/source-set-state"),
        all<{ concept_id: string; display_name: string }>("/api/tags/concepts"),
      ]);
      if (t !== ticket.current) return;
      setSources(s);
      setProfiles(p);
      setSets(d);
      setState(a);
      setConcepts(c);
      setReadable(true);
      setError("");
    } catch (e) {
      if (t === ticket.current) {
        setReadable(false);
        fail(e);
      }
    }
  }
  useEffect(() => {
    void refresh();
    return () => {
      ticket.current++;
    };
  }, []);
  useEffect(() => {
    guard(
      () =>
        !unsettled ||
        window.confirm("有来源操作正在保存或结果未知，确定离开？"),
    );
    const before = (e: BeforeUnloadEvent) => {
      if (unsettled) {
        e.preventDefault();
        e.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", before);
    return () => {
      guard(null);
      window.removeEventListener("beforeunload", before);
    };
  }, [unsettled, guard]);
  useEffect(() => {
    setPreview(null);
    setPartial(false);
  }, [target, JSON.stringify(scope)]);
  useEffect(() => {
    if (
      !job ||
      ["SUCCEEDED", "FAILED", "CANCELLED", "PARTIAL"].includes(job.state)
    )
      return;
    let live = true;
    const timer = setInterval(() => {
      void request<Job>(`/api/jobs/${job.job_id}`)
        .then((j) => {
          if (!live) return;
          setJob(j);
        })
        .catch((e) => {
          if (live) fail(e);
        });
    }, 1000);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [job?.job_id, job?.state]);
  useEffect(() => {
    if (!job || job.state !== "SUCCEEDED") return;
    let live = true;
    void request<SourceState>("/api/tags/source-set-state")
      .then((active) => {
        if (!live) return;
        setState(active);
        setMessage(
          job.checkpoint.projection_id === active.projection_id
            ? "投影已发布，当前指针已核对。"
            : "任务已完成，但当前投影已变化，请核对来源状态。",
        );
      })
      .catch((e) => {
        if (live) fail(e);
      });
    return () => {
      live = false;
    };
  }, [job?.job_id, job?.state]);
  useEffect(() => {
    if (!group || !["QUEUED", "RUNNING"].includes(group.state)) return;
    let live = true;
    const timer = setInterval(() => {
      void request<NonNullable<typeof group>>(
        `/api/tags/source-set-prediction-runs/${group.group_id}`,
      )
        .then((g) => {
          if (live) setGroup(g);
        })
        .catch((e) => {
          if (live) fail(e);
        });
    }, 1000);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [group?.group_id, group?.state]);
  async function accept(path: string, result: Record<string, unknown>) {
    setPreview(null);
    if (path === "/api/tags/source-sets")
      setTarget(String(result.source_set_id));
    if (result.job_id) {
      setJob({
        job_id: String(result.job_id),
        state: "QUEUED",
        checkpoint: {},
      });
      setJob(await request<Job>(`/api/jobs/${result.job_id}`));
    }
    if (result.group_id)
      setGroup(result as unknown as NonNullable<typeof group>);
    setPreview(null);
    await refresh();
  }
  async function write(path: string, body: object) {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    setError("");
    const op = { path, body };
    if (sessionStorage.getItem("pvi.pending") && !pending) {
      setMessage("其他页面有未知操作，请先查证后再提交。");
      setBusy(false);
      lock.current = false;
      return;
    }
    try {
      const outcome = await savedOperation<Record<string, unknown>, Operation>({
        path,
        body,
        storageKey: BOX,
        metadata: op,
        confirmed: () => {
          setPending(null);
          setMessage("操作已保存；任务完成后核对实际发布状态。");
        },
        refresh: (result) => accept(path, result),
      });
      if (outcome.state === "REFRESH_FAILED") {
        setMessage("操作已保存，但后续读取失败；请刷新状态，勿重复发布。");
      } else if (outcome.state === "UNKNOWN") {
        setPending(outcome.metadata);
        setMessage("结果待确认，请查证或重试原操作。");
      } else if (outcome.state === "REJECTED") {
        setMessage("未保存，请刷新状态后重试。");
      }
      if (outcome.state !== "SAVED") fail(outcome.error);
    } finally {
      lock.current = false;
      setBusy(false);
      requestAnimationFrame(() => statusFocus.current?.focus());
    }
  }
  async function prepare(deactivate = false) {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    setError("");
    setPreview(null);
    try {
      const p = await request<Preview>(
        deactivate
          ? "/api/tags/source-sets/deactivate-preview"
          : `/api/tags/source-sets/${target}/preview`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(
            deactivate
              ? {}
              : {
                  library_scope: {
                    mode: scope.length ? "FIXED_IDS" : "ALL_ENABLED",
                    ids: scope,
                  },
                  include_hidden: false,
                },
          ),
        },
      );
      setPreview(p);
      if (deactivate) setMessage("全部停用预览已准备；只保留人工标签。");
      else setMessage("固定范围预览已准备。");
      setDeactivate(deactivate);
    } catch (e) {
      fail(e);
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }
  const [deactivate, setDeactivate] = useState(false);
  const selectedSet = sets.find((s) => s.source_set_id === target);
  return (
    <section aria-label="模型来源管理" className="source-manager">
      <h2>模型来源与共同发布</h2>
      <p>
        高级操作。草案对比不会发布；切换集合后自动处理新图暂停，需另行确认。
      </p>
      {error && <p role="alert">{error}</p>}
      {message && (
        <p role="status" tabIndex={-1} ref={statusFocus}>
          {message}
        </p>
      )}
      <button
        disabled={busy}
        onClick={() => {
          setPreview(null);
          void refresh();
        }}
      >
        刷新来源状态
      </button>
      <p>
        当前集合：{state?.active_source_set_id?.slice(0, 12) || "尚未发布"} ·{" "}
        {!readable
          ? "状态待刷新"
          : state?.valid
            ? "可查询"
            : state?.reason_code || "正在读取"}{" "}
        · 代次 {state?.activation_revision ?? "—"}
      </p>
      <p>
        当前成员：
        {state?.members
          .map(
            (m) =>
              `${sources.find((s) => s.source_id === m.source_id)?.display_name || m.source_id.slice(0, 8)} / ${m.profile_id.slice(0, 8)}`,
          )
          .join("；") || "无"}
      </p>
      {sources.map((s) => (
        <article className="panel" key={s.source_id}>
          <h3>{s.display_name}</h3>
          <p>
            {s.state} · revision {s.revision}
          </p>
          <label>
            集合成员
            <select
              aria-label={`${s.display_name}集合profile`}
              disabled={locked}
              value={chosen[s.source_id] || ""}
              onChange={(e) =>
                setChosen({ ...chosen, [s.source_id]: e.target.value })
              }
            >
              <option value="">不加入</option>
              {profiles
                .filter((p) => p.model_source_id === s.source_id)
                .map((p) => (
                  <option
                    key={p.profile_id}
                    value={p.profile_id}
                    disabled={s.state !== "AVAILABLE"}
                  >
                    {p.profile_id.slice(0, 8)} · 词汇 {p.vocabulary_version}
                  </option>
                ))}
            </select>
          </label>
          {chosen[s.source_id] && (
            <p>
              阈值：
              {Object.entries(
                profiles.find((p) => p.profile_id === chosen[s.source_id])
                  ?.policy.thresholds || {},
              )
                .map(([category, threshold]) => `${category} ≥ ${threshold}`)
                .join("、")}
              ；权重指纹{" "}
              {profiles
                .find((p) => p.profile_id === chosen[s.source_id])
                ?.fingerprint.slice(0, 12)}
            </p>
          )}
          <button
            disabled={locked}
            onClick={() => {
              if (
                window.confirm(
                  `${s.display_name}：${s.state !== "AVAILABLE" ? "恢复信任（不自动发布）" : "撤销信任并使当前证据失效"}？`,
                )
              )
                void write(`/api/tags/model-sources/${s.source_id}/state`, {
                  state: s.state !== "AVAILABLE" ? "AVAILABLE" : "REVOKED",
                  expected_revision: s.revision,
                });
            }}
          >
            {s.state !== "AVAILABLE" ? "恢复来源信任" : "撤销来源信任"}
          </button>
          <button
            disabled={locked || s.state === "ARCHIVED"}
            onClick={() => {
              if (window.confirm("仅归档未被使用的来源，保留历史。继续？"))
                void write(`/api/tags/model-sources/${s.source_id}/state`, {
                  state: "ARCHIVED",
                  expected_revision: s.revision,
                });
            }}
          >
            归档来源
          </button>
        </article>
      ))}
      <details>
        <summary>跨来源互斥概念组（可选）</summary>
        <p>不按模型分数选择胜者。没有配置不表示已证明无冲突。</p>
        {concepts.map((c) => (
          <label key={c.concept_id}>
            <input
              type="checkbox"
              disabled={locked}
              checked={groupDraft.includes(c.concept_id)}
              onChange={(e) =>
                setGroupDraft(
                  e.target.checked
                    ? [...groupDraft, c.concept_id]
                    : groupDraft.filter((id) => id !== c.concept_id),
                )
              }
            />
            {c.display_name}
          </label>
        ))}
        <button
          disabled={locked || groupDraft.length < 2 || groupDraft.length > 8}
          onClick={() => {
            setGroups([...groups, groupDraft]);
            setGroupDraft([]);
          }}
        >
          添加互斥组
        </button>
        {groups.map((g, i) => (
          <p key={i}>
            {g
              .map(
                (id) =>
                  concepts.find((c) => c.concept_id === id)?.display_name || id,
              )
              .join(" / ")}{" "}
            <button
              disabled={locked}
              onClick={() => setGroups(groups.filter((_, j) => i !== j))}
            >
              移除此组
            </button>
          </p>
        ))}
      </details>
      <button
        disabled={locked || !Object.values(chosen).some(Boolean)}
        onClick={() =>
          void write("/api/tags/source-sets", {
            format_version: 1,
            aggregation_version: 1,
            conflict_groups: groups,
            members: Object.entries(chosen)
              .filter(([, id]) => id)
              .map(([source_id, profile_id]) => ({ source_id, profile_id })),
          })
        }
      >
        登记来源集合草案
      </button>
      <label>
        目标来源集合
        <select
          aria-label="目标来源集合"
          value={target}
          disabled={locked}
          onChange={(e) => setTarget(e.target.value)}
        >
          <option value="">请选择</option>
          {sets.map((s) => (
            <option key={s.source_set_id} value={s.source_set_id}>
              {s.definition.members
                .map(
                  (m) =>
                    sources.find((v) => v.source_id === m.source_id)
                      ?.display_name || m.source_id.slice(0, 8),
                )
                .join(" + ")}{" "}
              · {s.source_set_id.slice(0, 8)}
            </option>
          ))}
        </select>
      </label>
      {selectedSet && (
        <p>
          目标 {selectedSet.definition.members.length} 来源；当前{" "}
          {state?.members.length || 0} 来源。
          {selectedSet.definition.conflict_groups.length
            ? `${selectedSet.definition.conflict_groups.length} 个互斥组`
            : "未配置跨模型互斥规则"}
        </p>
      )}
      <fieldset disabled={locked}>
        <LibraryScope
          libraries={libraries}
          value={scope}
          onApply={setScope}
          label="发布固定图库范围"
        />
      </fieldset>
      <button disabled={locked || !target} onClick={() => void prepare()}>
        预览目标集合覆盖
      </button>
      <button
        disabled={locked || !state?.active_source_set_id}
        onClick={() => void prepare(true)}
      >
        预览停用所有模型
      </button>
      <button
        disabled={locked}
        onClick={() => void write("/api/tags/projections/rebuild", {})}
      >
        显式重建当前集合投影
      </button>
      {preview && (
        <div className="panel">
          <h3>{deactivate ? "停用全部模型预览" : "共同发布预览"}</h3>
          <p>
            {preview.coverage.total_assets} 张 ×{" "}
            {preview.coverage.sources.length} 来源 ={" "}
            {preview.coverage.total_pairs} 对；已就绪{" "}
            {preview.coverage.ready_pairs} 对
          </p>
          <p>
            全部来源完成 {preview.coverage.all_sources_ready} 张；任一来源完成{" "}
            {preview.coverage.any_source_ready} 张；冲突{" "}
            {preview.coverage.conflict_count} 张。
          </p>
          {preview.coverage.sources.map((s) => (
            <p key={s.source_id}>
              {sources.find((v) => v.source_id === s.source_id)?.display_name ||
                s.source_id}
              ：就绪 {s.READY}，失败 {s.FAILED}，未处理 {s.UNPROCESSED}，不支持{" "}
              {s.UNSUPPORTED}
            </p>
          ))}
          {!deactivate && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={partial}
                  disabled={locked}
                  onChange={(e) => setPartial(e.target.checked)}
                />
                明确允许部分覆盖，缺失判断保持未知
              </label>
              <button
                disabled={locked}
                onClick={() =>
                  void write(
                    `/api/tags/source-sets/${target}/prediction-runs`,
                    { selection_id: preview.selection_id },
                  )
                }
              >
                为固定范围计算所有来源
              </button>
            </>
          )}
          <button
            disabled={
              locked ||
              (!deactivate &&
                !partial &&
                preview.coverage.ready_pairs !== preview.coverage.total_pairs)
            }
            onClick={() => {
              if (
                deactivate &&
                !window.confirm("停用所有模型，保留人工标签及历史输出。确认？")
              )
                return;
              void write(
                deactivate
                  ? "/api/tags/source-sets/deactivate"
                  : `/api/tags/source-sets/${target}/activate`,
                {
                  selection_id: preview.selection_id,
                  expected_activation_revision: preview.activation_revision,
                  expected_projection_id: preview.expected_projection_id,
                  ...(deactivate
                    ? { confirm: true }
                    : { confirm_partial: partial }),
                },
              );
            }}
          >
            {deactivate ? "停用所有模型，保留人工标签" : "共同发布此来源集合"}
          </button>
        </div>
      )}
      {job && (
        <div className="panel">
          <p>
            投影任务 {job.state} · {job.error?.code}
          </p>
          {["QUEUED", "RUNNING"].includes(job.state) && (
            <button
              disabled={locked}
              onClick={() => void write(`/api/jobs/${job.job_id}/cancel`, {})}
            >
              取消投影构建
            </button>
          )}
          {["FAILED", "CANCELLED"].includes(job.state) && (
            <button
              disabled={locked}
              onClick={() => void write(`/api/jobs/${job.job_id}/retry`, {})}
            >
              重试原构建
            </button>
          )}
        </div>
      )}
      {group && (
        <div className="panel">
          <p>
            共同预测 {group.state}：成功 {group.progress.succeeded_pairs}/
            {group.progress.total_pairs} 对，失败 {group.progress.failed_pairs}
            ，未完成 {group.progress.pending_pairs}。取消不删除成功输出。
          </p>
          <button
            disabled={locked || !["QUEUED", "RUNNING"].includes(group.state)}
            onClick={() =>
              void write(
                `/api/tags/source-set-prediction-runs/${group.group_id}/cancel`,
                {},
              )
            }
          >
            取消共同预测
          </button>
          <button
            disabled={
              locked ||
              !["FAILED", "PARTIAL", "CANCELLED"].includes(group.state)
            }
            onClick={() =>
              void write(
                `/api/tags/source-set-prediction-runs/${group.group_id}/retry`,
                {},
              )
            }
          >
            重试未成功来源
          </button>
        </div>
      )}
      {pending && (
        <div role="alert">
          <p>操作结果未知，先查证，不以新目标重发。</p>
          <button
            disabled={busy}
            onClick={() => {
              setBusy(true);
              void resolvePending()
                .then(async (r) => {
                  if (r.state === "FOUND") {
                    const result = (
                      r as unknown as { result: Record<string, unknown> }
                    ).result;
                    sessionStorage.removeItem(BOX);
                    setPending(null);
                    setMessage("已查证保存。");
                    await accept(pending.path, result);
                  } else setMessage("暂无回执，请重试原操作。");
                })
                .catch(fail)
                .finally(() => setBusy(false));
            }}
          >
            查证来源操作
          </button>
          <button
            disabled={busy}
            onClick={() => void write(pending.path, pending.body)}
          >
            重试原来源操作
          </button>
        </div>
      )}
    </section>
  );
}
