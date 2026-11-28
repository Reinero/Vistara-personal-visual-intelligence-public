import { useEffect, useRef, useState } from "react";
import { APIError, mutate, request, resolvePending } from "../../shared/api";
import { ImageViewer } from "../library/ImageViewer";
import { PrivateImage } from "../../shared/PrivateImage";
import { API, Page, Project } from "./types";

type Member = {
  asset_id: string;
  ordinal: number;
  asset_reviewed: number;
  review_revision: number;
  available: boolean;
  width: number;
  height: number;
};
type Group = { group_id: string; members: Member[] };
type Groups = Page<Group> & {
  cluster_revision: number;
  cluster_version: string;
  candidate_ready: boolean;
  confirmed: boolean;
  compute_available: boolean;
  blocking_issue_count: number;
  stats: Record<string, number>;
};
type Pair = {
  pair_id: string;
  asset_low: string;
  asset_high: string;
  left_group: string;
  right_group: string;
  decision: string | null;
  revision: number;
  distance: number;
};
type Snapshot = {
  snapshot_id: string;
  checksum: string;
  validity: string;
  asset_count: number;
  query_count: number;
  created_at: string;
};
type Candidate = {
  display_name?: string;
  candidate_id: string;
  encoder_fingerprint: string;
  asset_count: number;
  available: boolean;
};
type Run = {
  run_id: string;
  snapshot_id: string;
  job_id: string;
  state: string;
  candidate_ids: string[];
  validity: string;
  error: { code: string } | null;
};
type Metrics = {
  queries: {
    query_id: string;
    ndcg: number;
    recall: number;
    attainable_recall_ratio: number;
    mrr: number;
  }[];
  macro: Record<string, number | null>;
  no_relevant_queries: string[];
};
type Report = {
  report_id: string;
  snapshot_id: string;
  job_id: string;
  state: string;
  validity: string;
  checksum: string | null;
  error: { code: string } | null;
  result: {
    models: Record<
      string,
      { overall: Metrics; groups: Record<string, Record<string, Metrics>> }
    >;
    release_gate: string;
    queries?: {
      query_version: string;
      text: string;
      language: string;
      category: string;
    }[];
    warnings?: Record<string, Record<string, string[]>>;
  } | null;
};
type GroupHistory = {
  cluster_version: string;
  created_at: string;
  operation: string;
  current: boolean;
  groups: {
    group_id: string;
    members: { asset_id: string; ordinal: number }[];
  }[];
};
type Preview = { body: object; title: string; groups: Group[] };
type Props = {
  project: Project;
  locked: boolean;
  onBusyChange: (value: boolean) => void;
  onChange: () => Promise<void>;
  onError: (e: unknown) => void;
  catalogKey: string;
};
const jobState: Record<string, string> = {
  QUEUED: "排队中",
  RUNNING: "执行中",
  SUCCEEDED: "已完成",
  FAILED: "失败",
  CANCELLED: "已取消",
  UNAVAILABLE: "工件不可读",
};
const outbox = "pvi.annotation.bpending";

export function WorkbenchPanel({
  project,
  locked,
  onBusyChange,
  onChange,
  onError,
  catalogKey,
}: Props) {
  const base = `${API}/${project.project_id}`;
  const [groups, setGroups] = useState<Groups | null>(null),
    [pairs, setPairs] = useState<Page<Pair>>({ items: [], next_cursor: null });
  const [filter, setFilter] = useState("PENDING"),
    [groupId, setGroupId] = useState(""),
    [mergeIds, setMergeIds] = useState<string[]>([]),
    [selected, setSelected] = useState<string[]>([]),
    [target, setTarget] = useState("");
  const [snapshots, setSnapshots] = useState<Snapshot[]>([]),
    [snapshotId, setSnapshotId] = useState(""),
    [candidates, setCandidates] = useState<Candidate[]>([]),
    [chosen, setChosen] = useState<string[]>([]),
    [runs, setRuns] = useState<Run[]>([]),
    [reports, setReports] = useState<Report[]>([]);
  const [groupHistory, setGroupHistory] = useState<Page<GroupHistory> | null>(
    null,
  );
  const [imageMember, setImageMember] = useState<Member | null>(null);
  const [previewReady, setPreviewReady] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false),
    [message, setMessage] = useState(""),
    [preview, setPreview] = useState<Preview | null>(null),
    [pending, setPending] = useState(!!sessionStorage.getItem(outbox));
  const requestSeq = useRef(0),
    pairPages = useRef(1),
    loadingPairs = useRef(false),
    working = useRef(false),
    alive = useRef(true),
    refreshRef = useRef<() => Promise<void>>(async () => {});
  const current = groups?.items.find((g) => g.group_id === groupId);
  const editable = project.available_actions.annotate.allowed;
  useEffect(() => {
    onBusyChange(busy || !!preview || !!imageMember);
  }, [busy, preview, imageMember, onBusyChange]);
  useEffect(
    () => () => {
      alive.current = false;
      requestSeq.current++;
      onBusyChange(false);
    },
    [onBusyChange],
  );
  useEffect(() => {
    if (!preview && !imageMember) return;
    const node = document.querySelector<HTMLElement>(".group-preview");
    const previous = document.activeElement as HTMLElement | null;
    node?.querySelector<HTMLElement>("button")?.focus();
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !working.current) {
        e.preventDefault();
        setPreview(null);
        setImageMember(null);
      }
      if (e.key === "Tab") {
        const nodes = Array.from(
          node?.querySelectorAll<HTMLElement>("button:not([disabled])") || [],
        );
        if (e.shiftKey && document.activeElement === nodes[0]) {
          e.preventDefault();
          nodes.at(-1)?.focus();
        } else if (!e.shiftKey && document.activeElement === nodes.at(-1)) {
          e.preventDefault();
          nodes[0]?.focus();
        }
      }
    };
    document.addEventListener("keydown", key);
    return () => {
      document.removeEventListener("keydown", key);
      previous?.focus();
    };
  }, [preview, imageMember]);

  async function all<T>(url: string): Promise<T[]> {
    let rows: T[] = [];
    let cursor: string | null = null;
    do {
      const page: Page<T> = await request<Page<T>>(
        url +
          (url.includes("?") ? "&" : "?") +
          "limit=200" +
          (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""),
      );
      rows = [...rows, ...page.items];
      cursor = page.next_cursor;
    } while (cursor);
    return rows;
  }
  async function refresh() {
    const sequence = ++requestSeq.current;
    const first = await request<Groups>(base + "/clusters?limit=200");
    let members = first.items,
      cursor = first.next_cursor;
    while (cursor) {
      const next = await request<Groups>(
        base + "/clusters?limit=200&cursor=" + encodeURIComponent(cursor),
      );
      members = [...members, ...next.items];
      cursor = next.next_cursor;
    }
    const readPairs = async () => {
      let page: Page<Pair> = { items: [], next_cursor: null };
      for (let i = 0; i < pairPages.current; i++) {
        const next = await request<Page<Pair>>(
          base +
            "/cluster-candidates?limit=12" +
            (filter ? "&state=" + filter : "") +
            (page.next_cursor
              ? "&cursor=" + encodeURIComponent(page.next_cursor)
              : ""),
        );
        page = { ...next, items: [...page.items, ...next.items] };
        if (!page.next_cursor || sequence !== requestSeq.current) break;
      }
      return page;
    };
    const [p, s, c, r, re] = await Promise.all([
      readPairs(),
      all<Snapshot>(base + "/snapshots"),
      all<Candidate>("/api/evaluation/retrieval-candidates"),
      all<Run>(base + "/ranking-runs"),
      all<Report>(base + "/reports"),
    ]);
    if (!alive.current || sequence !== requestSeq.current) return;
    setGroups({ ...first, items: members, next_cursor: null });
    setPairs(p);
    setSnapshots(s);
    setCandidates(c);
    setRuns(r);
    setReports(re);
    setGroupId((old) =>
      members.some((g) => g.group_id === old)
        ? old
        : members[0]?.group_id || "",
    );
    setMergeIds((old) =>
      old.filter((id) => members.some((g) => g.group_id === id)),
    );
    setSelected((old) =>
      old.filter((id) =>
        members.some((g) => g.members.some((a) => a.asset_id === id)),
      ),
    );
    setSnapshotId((old) =>
      s.some((item) => item.snapshot_id === old)
        ? old
        : s[0]?.snapshot_id || "",
    );
    if (!sessionStorage.getItem("pvi.pending")) {
      sessionStorage.removeItem(outbox);
      setPending(false);
    }
  }
  refreshRef.current = refresh;
  const lastCatalog = useRef(catalogKey);
  useEffect(() => {
    if (lastCatalog.current === catalogKey) return;
    lastCatalog.current = catalogKey;
    requestSeq.current++;
    setGroups(null);
    setPairs({ items: [], next_cursor: null });
    setImageMember(null);
    setPreview(null);
    setPreviewReady({});
    void refreshRef.current().catch((e) => onError(e));
  }, [catalogKey]);

  const error = (e: unknown) => {
    setMessage((e as Error).message);
    onError(e);
    setPending(
      !!sessionStorage.getItem(outbox) &&
        !!sessionStorage.getItem("pvi.pending"),
    );
  };
  useEffect(() => {
    void refresh().catch(error);
  }, [project.project_id, project.annotation_revision, filter]);
  useEffect(() => {
    const timer = setInterval(() => {
      if (
        !working.current &&
        !loadingPairs.current &&
        !sessionStorage.getItem("pvi.pending")
      )
        void refreshRef.current().catch(error);
    }, 3000);
    return () => clearInterval(timer);
  }, []);
  async function write<T>(path: string, body: object): Promise<T> {
    if (!sessionStorage.getItem("pvi.pending"))
      sessionStorage.setItem(outbox, JSON.stringify({ path, body }));
    const result = await mutate<T>(path, body);
    sessionStorage.removeItem(outbox);
    setPending(false);
    return result;
  }
  async function action(fn: () => Promise<void>, recovery = false) {
    if (working.current || (!recovery && locked && !preview)) return;
    working.current = true;
    onBusyChange(true);
    setBusy(true);
    setMessage("");
    requestSeq.current++;
    try {
      await fn();
      await refresh();
      await onChange();
    } catch (e) {
      error(e);
      if ((e as APIError).status === 409) await refresh().catch(error);
    } finally {
      working.current = false;
      if (alive.current) setBusy(false);
      if (!preview) onBusyChange(false);
    }
  }
  function plan(title: string, body: object, ids: string[]) {
    if (!groups) return;
    onBusyChange(true);
    setPreview({
      title,
      body: { ...body, expected_cluster_revision: groups.cluster_revision },
      groups: groups.items.filter((g) => ids.includes(g.group_id)),
    });
  }
  const snap = snapshots.find((s) => s.snapshot_id === snapshotId);
  const matchedRun = runs.find(
    (r) =>
      r.snapshot_id === snapshotId &&
      r.state === "SUCCEEDED" &&
      r.validity === "CURRENT" &&
      r.candidate_ids.length === chosen.length &&
      r.candidate_ids.every((id) => chosen.includes(id)),
  );
  const disabled = busy || locked || !editable;
  return (
    <section id="annotation-workbench" className="annotation-workbench">
      <h2>近重复复核与开发评测</h2>
      <p className="muted">
        候选仅供人工判断。分组不删除或合并原图；报告仅用于开发，封存评测未开放。
      </p>
      {message && (
        <p role="status" className="notice">
          {message}
        </p>
      )}
      {pending && (
        <div role="alert" className="notice">
          上次分组/评测操作待确认。
          <button
            disabled={busy}
            onClick={() =>
              action(async () => {
                const result = await resolvePending();
                if (result.state === "FOUND" || result.state === "NONE") {
                  sessionStorage.removeItem(outbox);
                  setPending(false);
                  setPreview(null);
                  setMessage("已查证保存结果");
                } else setMessage("尚未确认，可保持原参数同键重试");
              }, true)
            }
          >
            查证评测操作
          </button>
          <button
            disabled={busy}
            onClick={() =>
              action(async () => {
                const saved = JSON.parse(sessionStorage.getItem(outbox)!);
                await write(saved.path, saved.body);
                setPreview(null);
                setMessage("原操作已确认");
              }, true)
            }
          >
            重试原评测操作
          </button>
        </div>
      )}
      {!groups ? (
        <p>正在读取分组…</p>
      ) : (
        <>
          <p>
            已检查 {groups.stats.assets_reviewed}/{groups.stats.assets_total} 张
            · 待判断候选 {groups.stats.pairs_pending} · 不确定{" "}
            {groups.stats.pairs_unsure} · 分组冲突 {groups.stats.conflicts} ·{" "}
            {groups.confirmed ? "分组复核已确认" : "分组复核未确认"}
          </p>
          {!groups.candidate_ready && (
            <button
              disabled={disabled}
              onClick={() =>
                action(async () => {
                  await write(base + "/clusters/prepare", {});
                  setMessage("候选准备已排队，请等待 worker");
                })
              }
            >
              准备复核候选
            </button>
          )}
          <details className="panel" open>
            <summary>1. 全图检查与组成员维护</summary>
            <div className="toolbar">
              <label>
                当前分组
                <select
                  aria-label="当前复核分组"
                  disabled={busy}
                  value={groupId}
                  onChange={(e) => {
                    setGroupId(e.target.value);
                    setSelected([]);
                  }}
                >
                  {groups.items.map((g, i) => (
                    <option key={g.group_id} value={g.group_id}>
                      分组 {i + 1} · {g.members.length} 张
                    </option>
                  ))}
                </select>
              </label>
              <span>勾选图片用于拆分或移动；“已检查”单独保存。</span>
            </div>
            <button
              disabled={
                busy ||
                locked ||
                !groups.items.some((g) =>
                  g.members.some((a) => !a.asset_reviewed),
                )
              }
              onClick={() => {
                const index = groups.items.findIndex(
                  (g) => g.group_id === groupId,
                );
                const ordered = [
                  ...groups.items.slice(index + 1),
                  ...groups.items.slice(0, index + 1),
                ];
                const next = ordered.find((g) =>
                  g.members.some((a) => !a.asset_reviewed),
                );
                if (next) {
                  setGroupId(next.group_id);
                  setSelected([]);
                }
              }}
            >
              下一未检查组
            </button>
            <div className="cluster-gallery">
              {current?.members.map((a) => (
                <article className="panel" key={a.asset_id}>
                  {a.available ? (
                    <button
                      className="cluster-image-button"
                      disabled={busy || locked}
                      aria-label={`放大复核图片 ${a.ordinal + 1}`}
                      onClick={() => {
                        onBusyChange(true);
                        setImageMember(a);
                      }}
                    >
                      <PrivateImage
                        assetId={a.asset_id}
                        onReady={(ready) =>
                          setPreviewReady((old) => ({
                            ...old,
                            [a.asset_id]: ready,
                          }))
                        }
                        alt={`复核图片 ${a.ordinal + 1}`}
                      />
                    </button>
                  ) : (
                    <p>图片当前不可用</p>
                  )}
                  <p>图片 {a.ordinal + 1}</p>
                  <label>
                    <input
                      type="checkbox"
                      disabled={disabled}
                      checked={selected.includes(a.asset_id)}
                      onChange={(e) =>
                        setSelected((old) =>
                          e.target.checked
                            ? [...old, a.asset_id]
                            : old.filter((id) => id !== a.asset_id),
                        )
                      }
                    />
                    选择用于分组操作
                  </label>
                  <button
                    disabled={
                      disabled || !a.available || !previewReady[a.asset_id]
                    }
                    onClick={() =>
                      action(async () => {
                        await write(`${base}/assets/${a.asset_id}/review`, {
                          expected_review_revision: a.review_revision,
                          reviewed: !a.asset_reviewed,
                        });
                        setMessage("图片检查状态已保存");
                      })
                    }
                  >
                    {a.asset_reviewed ? "撤销此图检查" : "确认此图已检查"}
                  </button>
                </article>
              ))}
            </div>
            <div className="toolbar">
              <button
                disabled={
                  disabled ||
                  !current ||
                  selected.length === 0 ||
                  selected.length === current.members.length
                }
                onClick={() => {
                  if (current)
                    plan(
                      "将所选图片拆为独立组",
                      {
                        operation: "SPLIT",
                        group_id: current.group_id,
                        partitions: [
                          selected,
                          current.members
                            .filter((a) => !selected.includes(a.asset_id))
                            .map((a) => a.asset_id),
                        ],
                      },
                      [current.group_id],
                    );
                }}
              >
                将选中图片拆为一组
              </button>
              <select
                aria-label="移动目标组"
                disabled={busy}
                value={target}
                onChange={(e) => setTarget(e.target.value)}
              >
                <option value="">选择移动目标组</option>
                {groups.items
                  .filter((g) => g.group_id !== groupId)
                  .map((g) => (
                    <option value={g.group_id} key={g.group_id}>
                      分组 {groups.items.indexOf(g) + 1} · {g.members.length} 张
                    </option>
                  ))}
              </select>
              <button
                disabled={
                  disabled || !selected.length || !target || target === groupId
                }
                onClick={() =>
                  plan(
                    "移动所选成员",
                    {
                      operation: "MOVE",
                      asset_ids: selected,
                      target_group_id: target,
                    },
                    [groupId, target],
                  )
                }
              >
                预览移动
              </button>
            </div>
            <details>
              <summary>选择多个完整组进行合并</summary>
              <div className="cluster-options">
                {groups.items.map((g, i) => (
                  <label key={g.group_id}>
                    <input
                      type="checkbox"
                      disabled={disabled}
                      checked={mergeIds.includes(g.group_id)}
                      onChange={(e) =>
                        setMergeIds((old) =>
                          e.target.checked
                            ? [...old, g.group_id]
                            : old.filter((id) => id !== g.group_id),
                        )
                      }
                    />
                    分组 {i + 1}（{g.members.length} 张）
                  </label>
                ))}
              </div>
              <button
                disabled={disabled || mergeIds.length < 2}
                onClick={() =>
                  plan(
                    "合并所选完整组",
                    { operation: "MERGE", group_ids: mergeIds },
                    mergeIds,
                  )
                }
              >
                预览合并
              </button>
            </details>
          </details>
          <details className="panel">
            <summary>分组版本历史</summary>
            <button
              disabled={busy}
              onClick={() => {
                void request<Page<GroupHistory>>(base + "/clusters/history")
                  .then(setGroupHistory)
                  .catch(error);
              }}
            >
              读取分组历史
            </button>
            {groupHistory?.items.map((version) => (
              <details key={version.cluster_version}>
                <summary>
                  {new Date(version.created_at).toLocaleString()} ·{" "}
                  {(
                    {
                      INITIAL: "初始单图组",
                      MERGE: "合并",
                      SPLIT: "拆分",
                      MOVE: "移动",
                    } as Record<string, string>
                  )[version.operation] || version.operation}{" "}
                  · {version.groups.length} 组
                  {version.current ? " · 当前版本" : ""}
                </summary>
                {version.groups.map((g, i) => (
                  <p key={g.group_id}>
                    分组 {i + 1}：
                    {g.members.map((a) => `图片 ${a.ordinal + 1}`).join("、")}
                  </p>
                ))}
              </details>
            ))}
            {groupHistory?.next_cursor && (
              <button
                disabled={busy}
                onClick={() => {
                  void request<Page<GroupHistory>>(
                    base +
                      "/clusters/history?cursor=" +
                      encodeURIComponent(groupHistory.next_cursor!),
                  )
                    .then((r) =>
                      setGroupHistory((old) => ({
                        ...r,
                        items: [...(old?.items || []), ...r.items],
                      })),
                    )
                    .catch(error);
                }}
              >
                加载更早分组版本
              </button>
            )}
          </details>
          <details className="panel" open>
            <summary>2. 近重复候选判断</summary>
            <select
              aria-label="候选判断筛选"
              value={filter}
              disabled={busy}
              onChange={(e) => {
                requestSeq.current++;
                pairPages.current = 1;
                setPairs({ items: [], next_cursor: null });
                setFilter(e.target.value);
              }}
            >
              {[
                ["PENDING", "待判断"],
                ["UNSURE", "不确定"],
                ["SAME", "同一画面"],
                ["DIFFERENT", "不同图"],
                ["", "全部"],
              ].map(([v, t]) => (
                <option key={v} value={v}>
                  {t}
                </option>
              ))}
            </select>
            {pairs.items.length === 0 && (
              <p>此筛选下没有候选；仍需逐图检查并确认完整分组。</p>
            )}
            {pairs.items.map((pair) => (
              <article className="candidate-pair" key={pair.pair_id}>
                <div className="pair-images">
                  {[pair.asset_low, pair.asset_high].map((aid) => {
                    const member = groups.items
                      .flatMap((g) => g.members)
                      .find((a) => a.asset_id === aid);
                    return member?.available ? (
                      <button
                        key={aid}
                        className="cluster-image-button"
                        disabled={busy || locked}
                        aria-label={`放大候选图片 ${member.ordinal + 1}`}
                        onClick={() => {
                          onBusyChange(true);
                          setImageMember(member);
                        }}
                      >
                        <PrivateImage
                          key={aid}
                          assetId={aid}
                          onReady={(ready) =>
                            setPreviewReady((old) => ({ ...old, [aid]: ready }))
                          }
                          alt={`候选图片 ${member.ordinal + 1}`}
                        />
                      </button>
                    ) : (
                      <p key={aid}>图片不可用</p>
                    );
                  })}
                </div>
                <p>
                  候选相似度线索：dHash 距离 {pair.distance}，不是同图结论。
                </p>
                <div className="toolbar">
                  {[
                    ["SAME", "同一画面变体"],
                    ["DIFFERENT", "不同图"],
                    ["UNSURE", "不确定"],
                  ].map(([decision, label]) => (
                    <button
                      key={decision}
                      disabled={
                        disabled ||
                        (decision !== "UNSURE" &&
                          (!previewReady[pair.asset_low] ||
                            !previewReady[pair.asset_high]))
                      }
                      onClick={() =>
                        action(async () => {
                          await write(
                            `${base}/cluster-candidates/${pair.pair_id}/review`,
                            { expected_pair_revision: pair.revision, decision },
                          );
                          if (
                            decision === "SAME" &&
                            pair.left_group !== pair.right_group
                          )
                            setMergeIds([pair.left_group, pair.right_group]);
                          setMessage(
                            decision === "SAME"
                              ? "判断已保存；如需合并，请在上方预览并确认两个完整组"
                              : "候选判断已保存",
                          );
                        })
                      }
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </article>
            ))}
            {pairs.next_cursor && (
              <button
                disabled={busy}
                onClick={() => {
                  if (loadingPairs.current) return;
                  loadingPairs.current = true;
                  pairPages.current++;
                  void refresh()
                    .catch(error)
                    .finally(() => {
                      loadingPairs.current = false;
                    });
                }}
              >
                加载更多候选
              </button>
            )}
          </details>
          <button
            className="primary"
            disabled={
              disabled ||
              !groups.candidate_ready ||
              groups.stats.assets_reviewed !== groups.stats.assets_total ||
              !!groups.stats.pairs_pending ||
              !!groups.stats.pairs_unsure ||
              !!groups.stats.conflicts ||
              !!groups.stats.unavailable ||
              groups.confirmed
            }
            onClick={() =>
              action(async () => {
                await write(base + "/clusters/confirm", {
                  expected_cluster_revision: groups.cluster_revision,
                });
                setMessage("完整分组复核已确认；后续修改会使确认失效");
              })
            }
          >
            确认全部分组复核
          </button>
          <details className="panel" open>
            <summary>3. 冻结快照与开发报告</summary>
            {groups.blocking_issue_count > 0 && (
              <p role="status">
                还有 {groups.blocking_issue_count} 个问题阻止冻结快照。
                <a href="#annotation-issues">处理查询语义或图片问题</a>
              </p>
            )}
            {project.state === "DRAFT" && (
              <p>请先在项目上方确认查询方案；草案试标仍会保留。</p>
            )}
            {(!project.progress.total ||
              project.progress.graded !== project.progress.total) && (
              <p>需要完成固定池全部相关性判断，跳过与未判断项不计作完成。</p>
            )}

            <p>
              快照固定当前完整判断、分组和图片池。后续修正不改旧内容，旧结果会标为过期。
            </p>
            <button
              disabled={
                disabled ||
                !groups.confirmed ||
                groups.blocking_issue_count > 0 ||
                !["ACTIVE", "COMPLETED"].includes(project.state) ||
                project.progress.graded !== project.progress.total ||
                !project.progress.total
              }
              onClick={() =>
                action(async () => {
                  setMessage("正在核验原文件并冻结，期间请勿修改素材");
                  const result = await write<Snapshot>(base + "/snapshots", {
                    expected_annotation_revision: project.annotation_revision,
                    expected_cluster_revision: groups.cluster_revision,
                  });
                  setSnapshotId(result.snapshot_id);
                  setMessage("不可变快照已保存");
                })
              }
            >
              冻结开发快照
            </button>
            <label>
              评测快照
              <select
                aria-label="评测快照"
                value={snapshotId}
                onChange={(e) => {
                  setSnapshotId(e.target.value);
                  setChosen([]);
                }}
              >
                <option value="">尚无快照</option>
                {snapshots.map((s) => (
                  <option key={s.snapshot_id} value={s.snapshot_id}>
                    {new Date(s.created_at).toLocaleString()} · {s.asset_count}{" "}
                    图 / {s.query_count} 查询 ·{" "}
                    {s.validity === "CURRENT"
                      ? "当前"
                      : s.validity === "INVALID"
                        ? "校验失败"
                        : "已过期"}
                  </option>
                ))}
              </select>
            </label>
            <p>
              选择最多 4
              个已登记候选；运行时校验完整覆盖固定池，不改变当前搜索索引。
            </p>
            {candidates.length === 0 && (
              <p>暂无候选。请先在搜索页构建真实索引；无需启用为当前索引。</p>
            )}
            {candidates.map((c) => (
              <label key={c.candidate_id}>
                <input
                  type="checkbox"
                  disabled={
                    disabled ||
                    !c.available ||
                    (!chosen.includes(c.candidate_id) && chosen.length >= 4)
                  }
                  checked={chosen.includes(c.candidate_id)}
                  onChange={(e) =>
                    setChosen((old) =>
                      e.target.checked
                        ? [...old, c.candidate_id]
                        : old.filter((id) => id !== c.candidate_id),
                    )
                  }
                />
                候选 {c.display_name || c.candidate_id.slice(0, 8)} ·{" "}
                {c.candidate_id.slice(0, 8)} · {c.asset_count} 张 · 编码器{" "}
                {c.encoder_fingerprint.slice(0, 10)}
                {!c.available ? " · 编码能力未启用" : ""}
              </label>
            ))}
            <div className="toolbar">
              <button
                disabled={
                  disabled ||
                  !groups.compute_available ||
                  !snap ||
                  snap.validity !== "CURRENT" ||
                  !chosen.length
                }
                onClick={() =>
                  action(async () => {
                    await write(base + "/ranking-runs", {
                      snapshot_id: snapshotId,
                      candidate_ids: chosen,
                    });
                    setMessage("固定候选排名已排队，可在任务中心查看或取消");
                  })
                }
              >
                生成固定候选排名
              </button>
              <button
                disabled={
                  disabled ||
                  !groups.compute_available ||
                  !snap ||
                  snap.validity !== "CURRENT" ||
                  !matchedRun
                }
                onClick={() =>
                  action(async () => {
                    await write(base + "/reports", {
                      snapshot_id: snapshotId,
                      registered_candidate_ids: chosen,
                      ranking_run_id: matchedRun?.run_id,
                    });
                    setMessage("开发报告已排队");
                  })
                }
              >
                生成开发报告
              </button>
            </div>
            {runs.map((r) => (
              <div className="library-row" key={r.run_id}>
                <span>
                  排名 {r.run_id.slice(0, 8)} · {jobState[r.state] || r.state} ·{" "}
                  {r.validity === "CURRENT" ? "当前快照" : "快照已过期"}{" "}
                  {r.error?.code}
                </span>
                {["QUEUED", "RUNNING"].includes(r.state) && (
                  <button
                    disabled={disabled}
                    onClick={() =>
                      action(async () => {
                        await write(`/api/jobs/${r.job_id}/cancel`, {});
                      })
                    }
                  >
                    取消排名
                  </button>
                )}
                {["FAILED", "CANCELLED"].includes(r.state) && (
                  <button
                    disabled={
                      disabled ||
                      !groups.compute_available ||
                      r.validity !== "CURRENT"
                    }
                    onClick={() =>
                      action(async () => {
                        await write(`/api/jobs/${r.job_id}/retry`, {});
                      })
                    }
                  >
                    重试排名
                  </button>
                )}
              </div>
            ))}
            {reports.map((r) => (
              <article className="panel" key={r.report_id}>
                <h3>
                  开发报告 · {jobState[r.state] || r.state} ·{" "}
                  {r.validity === "CURRENT"
                    ? "当前证据"
                    : r.validity === "INVALID"
                      ? "工件校验失败"
                      : "证据已过期"}
                </h3>
                <p>
                  仅用于开发 · 正式发布 Gate 未运行（NOT_RUN）。{r.error?.code}
                </p>
                {r.result?.warnings &&
                  Object.values(r.result.warnings).some((values) =>
                    Object.values(values).some((w) => w.length > 0),
                  ) && (
                    <p role="status">
                      部分查询被模型截断；此报告对应实际截断后的检索行为。
                    </p>
                  )}
                {r.result &&
                  Object.entries(r.result.models).map(([id, m]) => (
                    <div key={id}>
                      <h4>候选 {id.slice(0, 8)}</h4>
                      <table>
                        <thead>
                          <tr>
                            <th>指标</th>
                            <th>宏平均 @10</th>
                          </tr>
                        </thead>
                        <tbody>
                          {Object.entries(m.overall.macro).map(
                            ([metric, value]) => (
                              <tr key={metric}>
                                <td>
                                  {{
                                    ndcg: "nDCG",
                                    recall: "原始召回率",
                                    attainable_recall_ratio: "可达召回比",
                                    mrr: "MRR",
                                  }[metric] || metric}
                                </td>
                                <td>
                                  {value === null
                                    ? "无可计算相关查询"
                                    : value.toFixed(4)}
                                </td>
                              </tr>
                            ),
                          )}
                        </tbody>
                      </table>
                      <details>
                        <summary>逐查询指标</summary>
                        {(r.result!.queries || []).map((q) => {
                          const metric = m.overall.queries.find(
                            (value) => value.query_id === q.query_version,
                          );
                          return (
                            <p key={q.query_version}>
                              {q.text} ·{" "}
                              {metric
                                ? `nDCG ${metric.ndcg.toFixed(4)} / 原始召回 ${metric.recall.toFixed(4)} / MRR ${metric.mrr.toFixed(4)}`
                                : "该查询在固定池中无相关图，单列不计均值"}
                            </p>
                          );
                        })}
                      </details>
                      <p>
                        无相关图片查询：{m.overall.no_relevant_queries.length}
                        （不混入均值）
                      </p>
                      {Object.entries(m.groups).map(([field, values]) => (
                        <details key={field}>
                          <summary>
                            按{field === "language" ? "语言" : "类别"}分组
                          </summary>
                          {Object.entries(values).map(([value, metrics]) => (
                            <p key={value}>
                              {value} · nDCG{" "}
                              {metrics.macro.ndcg?.toFixed(4) ?? "无相关查询"} ·
                              原始召回 {metrics.macro.recall?.toFixed(4) ?? "—"}
                            </p>
                          ))}
                        </details>
                      ))}
                    </div>
                  ))}
                {["FAILED", "CANCELLED"].includes(r.state) && (
                  <button
                    disabled={
                      disabled ||
                      !groups.compute_available ||
                      r.validity !== "CURRENT"
                    }
                    onClick={() =>
                      action(async () => {
                        await write(`/api/jobs/${r.job_id}/retry`, {});
                      })
                    }
                  >
                    重试报告
                  </button>
                )}
              </article>
            ))}
          </details>
        </>
      )}
      {imageMember && (
        <div className="backdrop">
          <div
            className="dialog group-preview"
            role="dialog"
            aria-modal="true"
            aria-label="查看复核图片"
          >
            <button autoFocus onClick={() => setImageMember(null)}>
              关闭复核大图
            </button>
            <p>仅查看图片，不提交判断。</p>
            <ImageViewer
              assetId={imageMember.asset_id}
              width={imageMember.width}
              height={imageMember.height}
              alt={`复核图片 ${imageMember.ordinal + 1}`}
            />
          </div>
        </div>
      )}
      {preview && (
        <div className="backdrop">
          <div
            className="dialog group-preview"
            role="dialog"
            aria-modal="true"
            aria-label="确认分组变更"
          >
            <h3>{preview.title}</h3>
            <p>
              影响以下完整组，共{" "}
              {preview.groups.reduce((n, g) => n + g.members.length, 0)}{" "}
              张图片；原文件不会改变。确认后会产生新分组版本。
            </p>
            <div className="cluster-gallery">
              {preview.groups.map((g, i) => (
                <div key={g.group_id}>
                  <strong>涉及分组 {i + 1}</strong>
                  {g.members.map((a) => (
                    <div key={a.asset_id}>
                      {a.available && (
                        <PrivateImage
                          assetId={a.asset_id}
                          onReady={(ready) =>
                            setPreviewReady((old) => ({
                              ...old,
                              [a.asset_id]: ready,
                            }))
                          }
                          alt={`受影响图片 ${a.ordinal + 1}`}
                        />
                      )}
                      <span>图片 {a.ordinal + 1}</span>
                    </div>
                  ))}
                </div>
              ))}
            </div>
            <button disabled={busy} onClick={() => setPreview(null)}>
              取消变更
            </button>
            <button
              className="primary"
              disabled={busy}
              onClick={() =>
                action(async () => {
                  await write(base + "/clusters/revise", preview.body);
                  setPreview(null);
                  setMergeIds([]);
                  setSelected([]);
                  setMessage("分组变更已保存，请重新确认完整复核");
                })
              }
            >
              确认分组变更
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
