import { useCallback, useEffect, useRef, useState } from "react";
import {
  APIError,
  isUserAliasPath,
  Library,
  mutate as sendMutation,
  request,
  resolvePending,
} from "../../shared/api";
import { PrivateImage } from "../../shared/PrivateImage";
import { WorkbenchPanel } from "./WorkbenchPanel";
import { resumeViewSessionId, viewSessionId } from "./viewSession";
import { ImageViewer } from "../library/ImageViewer";
import {
  API,
  AnnotationQuery,
  Event,
  Issue,
  Item,
  Page,
  Project,
  names,
} from "./types";

type IssueAudit = {
  event_seq: number;
  created_at: string;
  data: {
    action?: string;
    resolution?: string;
    text?: string;
    description?: string;
  };
};

type Props = {
  projectId: string | null;
  libraries: Library[];
  navigate: (path: string) => void;
  onError: (e: unknown) => void;
  guard: (fn: (() => boolean) | null) => void;
  catalogKey: string;
};
export function AnnotationPage({
  projectId,
  libraries,
  navigate,
  onError,
  guard,
  catalogKey,
}: Props) {
  const pendingWrite = useRef<{ path: string; body: object } | null>(null);
  const [issueHistories, setIssueHistories] = useState<
    Record<string, Page<IssueAudit>>
  >({});
  const [recoveryText, setRecoveryText] = useState<Record<string, string>>({});
  async function mutate<T>(path: string, body: object = {}): Promise<T> {
    if (!sessionStorage.getItem("pvi.pending")) {
      pendingWrite.current = { path, body };
      const sensitive = ["name", "text", "description", "resolution", "note"];
      const fields = Object.keys(body).filter((k) => sensitive.includes(k));
      const safe = Object.fromEntries(
        Object.entries(body).filter(([k]) => !fields.includes(k)),
      );
      sessionStorage.setItem(
        "pvi.annotation.opmeta",
        JSON.stringify({ path, safe, fields }),
      );
    }
    const result = await sendMutation<T>(path, body);
    acknowledge(path);
    return result;
  }
  const [unavailable, setUnavailable] = useState(false);
  const [projectCursor, setProjectCursor] = useState<string | null>(null),
    [issueCursor, setIssueCursor] = useState<string | null>(null),
    [historyCursor, setHistoryCursor] = useState<string | null>(null);
  const [previewVersion, setPreviewVersion] = useState(0);
  const [projects, setProjects] = useState<Project[]>([]),
    [project, setProject] = useState<Project | null>(null);
  const [templates, setTemplates] = useState<
    {
      template_id: string;
      template_version: string;
      name: string;
      asset_count: number;
    }[]
  >([]);
  const [queries, setQueries] = useState<AnnotationQuery[]>([]),
    [items, setItems] = useState<Item[]>([]),
    [cursor, setCursor] = useState<string | null>(null);
  const [queryId, setQueryId] = useState(""),
    [item, setItem] = useState<Item | null>(null),
    [issues, setIssues] = useState<Issue[]>([]),
    [events, setEvents] = useState<Event[]>([]);
  const [busy, setBusy] = useState(false),
    [notice, setNotice] = useState(""),
    [ready, setReady] = useState(false),
    [autoNext, setAutoNext] = useState(true),
    [zoom, setZoom] = useState(false);
  const [name, setName] = useState("我的开发标注"),
    [libraryId, setLibraryId] = useState(""),
    [templateId, setTemplateId] = useState(""),
    [count, setCount] = useState(200),
    [small, setSmall] = useState(false);
  const [queryText, setQueryText] = useState(""),
    [language, setLanguage] = useState("zh"),
    [category, setCategory] = useState("OTHER"),
    [intent, setIntent] = useState(""),
    [editing, setEditing] = useState<AnnotationQuery | null>(null);
  const [description, setDescription] = useState(""),
    [issueType, setIssueType] = useState("QUERY_AMBIGUOUS"),
    [skipIssue, setSkipIssue] = useState(false),
    [feedback, setFeedback] = useState(false);
  const [feedbackTarget, setFeedbackTarget] = useState<{
    query_version: string | null;
    asset_id: string | null;
    item_id: string | null;
    revision: number;
    state: string;
    query_text: string;
  } | null>(null);
  const [issueQueryResolution, setIssueQueryResolution] = useState<
    Record<string, string>
  >({});
  const [issueNotes, setIssueNotes] = useState<Record<string, string>>({}),
    [filter, setFilter] = useState("");
  const [unknown, setUnknown] = useState(
      !!sessionStorage.getItem("pvi.pending"),
    ),
    [notFound, setNotFound] = useState(false);
  const [issueIdentity, setIssueIdentity] = useState(
    () =>
      sessionStorage.getItem("pvi.annotation.issue_id") || crypto.randomUUID(),
  );
  const [last, setLast] = useState<{
    event: string;
    item: string;
    revision: number;
  } | null>(null);
  const [sessionId, setSessionId] = useState(() => {
    sessionStorage.setItem("pvi.annotation.view", viewSessionId);
    return viewSessionId;
  });
  function pendingPath() {
    return JSON.parse(
      sessionStorage.getItem("pvi.pending") ||
        sessionStorage.getItem("pvi.annotation.opmeta") ||
        "{}",
    ).path as string | undefined;
  }
  function acknowledge(path?: string) {
    pendingWrite.current = null;
    sessionStorage.removeItem("pvi.annotation.opmeta");
    sessionStorage.removeItem("pvi.annotation.score");
    if (path?.endsWith("/issues")) {
      sessionStorage.removeItem("pvi.annotation.issue_id");
      setIssueIdentity(crypto.randomUUID());
      setFeedback(false);
      setFeedbackTarget(null);
      setDescription("");
      setSkipIssue(false);
    }
    if (path?.endsWith("/queries") || path?.endsWith("/revise")) {
      setQueryText("");
      setEditing(null);
      setIntent("");
    }
  }
  function beginFeedback() {
    const selected = current.current;
    setFeedbackTarget({
      query_version: selected?.query_version || queryId || null,
      asset_id: selected?.asset_id || null,
      item_id: selected?.item_id || null,
      revision: selected?.revision || 0,
      state: selected?.state || "UNKNOWN",
      query_text: selected?.query_text || "项目问题",
    });
    setFeedback(true);
    setSkipIssue(false);
    sessionStorage.setItem("pvi.annotation.issue_id", issueIdentity);
  }
  const projectEpoch = useRef(0),
    refreshEpoch = useRef(0),
    listEpoch = useRef(0);
  const latestProject = useRef<Project | null>(null);
  latestProject.current = project;
  const scoringLayout = useRef<HTMLDivElement>(null),
    scoringVisible = useRef(false);
  const serial = useRef(0),
    saving = useRef(false),
    current = useRef<Item | null>(null),
    qref = useRef(""),
    filterRef = useRef(""),
    down = useRef(false);
  const handleWorkbenchBusy = useCallback((value: boolean) => {
    saving.current = value;
    setBusy(value);
  }, []);
  current.current = item;
  qref.current = queryId;
  filterRef.current = filter;
  const dirty =
    !!queryText ||
    !!description ||
    Object.values(issueNotes).some(Boolean) ||
    Object.values(issueQueryResolution).some(Boolean);
  const pid = projectId,
    base = pid ? `${API}/${pid}` : "";
  const reportError = useCallback(
    (e: unknown) => {
      onError(e);
      if ((e as APIError).code === "CAPABILITY_DISABLED") setUnavailable(true);
      setNotice((e as Error).message);
      setUnknown(!!sessionStorage.getItem("pvi.pending"));
    },
    [onError],
  );
  const errorRef = useRef(reportError);
  errorRef.current = reportError;
  useEffect(() => {
    guard(
      () =>
        !saving.current &&
        (!dirty ||
          confirm("还有未提交的文字，离开会丢弃。已保存判断不会丢失。继续？")),
    );
    return () => guard(null);
  }, [dirty, guard]);
  useEffect(() => {
    const warn = (e: BeforeUnloadEvent) => {
      if (dirty || saving.current) {
        e.preventDefault();
        e.returnValue = "请先确认保存";
      }
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  async function openItem(id: string, persist = true) {
    const sequence = ++serial.current;
    setReady(false);
    setZoom(false);
    setEvents([]);
    setHistoryCursor(null);
    const next = await request<Item>(`${base}/items/${id}`);
    if (sequence !== serial.current) return;
    if (
      persist &&
      latestProject.current?.available_actions.annotate.allowed &&
      !sessionStorage.getItem("pvi.pending")
    ) {
      const position = await request<{ revision: number } | null>(
        `${base}/position?view_session_id=${sessionId}`,
      );
      if (sequence !== serial.current) return;
      try {
        await mutate(`${base}/position`, {
          view_session_id: sessionId,
          item_id: id,
          expected_position_revision: position?.revision || 0,
        });
      } catch (e) {
        if ((e as APIError).code === "ANNOTATION_REVISION_CONFLICT") {
          const id = crypto.randomUUID();
          sessionStorage.setItem("pvi.annotation.view", id);
          setSessionId(id);
        } else throw e;
      }
    }
    if (sequence !== serial.current) return;
    setItem(next);
    setQueryId(next.query_version);
    qref.current = next.query_version;
    setPreviewVersion((v) => v + 1);
  }
  async function loadItems(
    qid = qref.current,
    next: string | null = null,
    state = filterRef.current,
  ) {
    const epoch = projectEpoch.current,
      requestId = ++listEpoch.current;
    const params = new URLSearchParams({ limit: "12" });
    if (qid) params.set("query_version", qid);
    if (state) params.set("state", state);
    if (next) params.set("cursor", next);
    const page = await request<Page<Item>>(`${base}/items?${params}`);
    if (epoch !== projectEpoch.current || requestId !== listEpoch.current)
      return [];
    setItems((old) =>
      next
        ? [
            ...old,
            ...page.items.filter(
              (i) => !old.some((o) => o.item_id === i.item_id),
            ),
          ]
        : page.items,
    );
    setCursor(page.next_cursor);
    return page.items;
  }
  async function refresh(initial = false) {
    const epoch = projectEpoch.current,
      requestId = ++refreshEpoch.current;
    const stale = () =>
      epoch !== projectEpoch.current || requestId !== refreshEpoch.current;
    if (!pid) {
      const [p, t] = await Promise.all([
        request<Page<Project>>(API + "?limit=200"),
        request<Page<(typeof templates)[number]>>(
          "/api/evaluation/annotation-templates",
        ),
      ]);
      if (stale()) return;
      setProjects(p.items);
      setProjectCursor(p.next_cursor);
      setTemplates(t.items);
      return;
    }
    const p = await request<Project>(base);
    if (stale()) return;
    setProject(p);
    latestProject.current = p;
    if (["PREPARING", "PREPARE_FAILED"].includes(p.state)) return;
    const [qs, iss] = await Promise.all([
      request<Page<AnnotationQuery>>(base + "/queries"),
      request<Page<Issue>>(base + "/issues?limit=200"),
    ]);
    if (stale()) return;
    setQueries(qs.items);
    setIssues(iss.items);
    setIssueCursor(iss.next_cursor);
    if (initial) {
      const own = await request<{ item_id: string } | null>(
        `${base}/position?view_session_id=${sessionId}`,
      );
      const previous =
        !own && resumeViewSessionId
          ? await request<{ item_id: string } | null>(
              `${base}/position?view_session_id=${resumeViewSessionId}`,
            )
          : null;
      const pos =
        own ||
        previous ||
        (await request<{ item_id: string } | null>(base + "/position"));
      const qid =
        qs.items.find((q) => q.review_status === "ACCEPTED")?.query_version ||
        qs.items[0]?.query_version ||
        "";
      if (stale()) return;
      setQueryId(qid);
      qref.current = qid;
      const rows = await loadItems(qid);
      if (stale()) return;
      if (pos) {
        try {
          await openItem(pos.item_id, true);
          const saved = await request<Item>(`${base}/items/${pos.item_id}`);
          if (!stale()) await loadItems(saved.query_version);
          return;
        } catch (e) {
          if ((e as APIError).status !== 404) throw e;
        }
      }
      if (rows[0]) await openItem(rows[0].item_id, true);
    } else {
      await loadItems();
      if (stale()) return;
      if (current.current) {
        const currentId = current.current.item_id,
          navigationId = serial.current;
        try {
          const value = await request<Item>(`${base}/items/${currentId}`);
          if (stale() || navigationId !== serial.current) return;
          if (value.availability !== "AVAILABLE") setReady(false);
          setItem(value);
        } catch (e) {
          if ((e as APIError).status === 404) {
            setItem(null);
            setReady(false);
          } else throw e;
        }
      }
    }
  }
  const lastCatalog = useRef(catalogKey);
  useEffect(() => {
    if (lastCatalog.current === catalogKey) return;
    lastCatalog.current = catalogKey;
    serial.current++;
    setReady(false);
    setItem(null);
    setZoom(false);
    void refresh(true).catch((e) => errorRef.current(e));
  }, [catalogKey]);
  useEffect(() => {
    if (!zoom) return;
    const previous = document.activeElement as HTMLElement | null;
    const dialog = document.querySelector<HTMLElement>(".annotation-zoom");
    dialog?.querySelector<HTMLButtonElement>("button")?.focus();
    const trap = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setZoom(false);
      }
      if (e.key === "Tab") {
        const nodes = Array.from(
          dialog?.querySelectorAll<HTMLElement>(
            'button:not([disabled]),[tabindex="0"]',
          ) || [],
        );
        const first = nodes[0],
          last = nodes[nodes.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last?.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first?.focus();
        }
      }
    };
    document.addEventListener("keydown", trap);
    return () => {
      document.removeEventListener("keydown", trap);
      previous?.focus();
    };
  }, [zoom]);
  const refreshRef = useRef(refresh);
  refreshRef.current = refresh;
  useEffect(() => {
    projectEpoch.current++;
    refreshEpoch.current++;
    listEpoch.current++;
    serial.current++;
    setUnavailable(false);
    setProject(null);
    setItem(null);
    setItems([]);
    setQueries([]);
    setLast(null);
    setIssueHistories({});
    setEditing(null);
    setFeedback(false);
    setFeedbackTarget(null);
    setSkipIssue(false);
    setZoom(false);
    setEvents([]);
    setHistoryCursor(null);
    setRecoveryText({});
    setQueryId("");
    qref.current = "";
    setFilter("");
    filterRef.current = "";
    setQueryText("");
    setDescription("");
    setIssueNotes({});
    setNotice("");
    const epoch = projectEpoch.current;
    void (async () => {
      if (
        sessionStorage.getItem("pvi.pending") &&
        !isUserAliasPath(pendingPath())
      ) {
        const path = pendingPath();
        let resolved = await resolvePending();
        if (resolved.state === "NOT_FOUND") {
          await new Promise((r) => setTimeout(r, 250));
          resolved = await resolvePending();
        }
        if (epoch !== projectEpoch.current) return;
        setUnknown(resolved.state === "NOT_FOUND");
        setNotFound(resolved.state === "NOT_FOUND");
        if (resolved.state !== "NOT_FOUND") {
          acknowledge(path);
          setNotice("已自动查证上次保存结果");
        }
      }
      if (epoch === projectEpoch.current) await refresh(true);
    })().catch((e) => errorRef.current(e));
    return () => {
      serial.current++;
      projectEpoch.current++;
      refreshEpoch.current++;
      listEpoch.current++;
    };
  }, [pid]);
  useEffect(() => {
    const timer = setInterval(() => {
      if (!saving.current && !sessionStorage.getItem("pvi.pending")) {
        if (!pid) void refreshRef.current().catch((e) => errorRef.current(e));
        else {
          const epoch = projectEpoch.current;
          void request<Project>(`${API}/${pid}`)
            .then((p) => {
              if (epoch !== projectEpoch.current || saving.current) return;
              if (
                p.annotation_revision !==
                  latestProject.current?.annotation_revision ||
                p.state !== latestProject.current?.state
              )
                return refreshRef.current(!current.current);
            })
            .catch((e) => errorRef.current(e));
        }
      }
    }, 3000);
    return () => clearInterval(timer);
  }, [pid]);
  useEffect(() => {
    const focus = () => {
      setReady(false);
      if (current.current) {
        setItem(null);
        void refreshRef.current(true).catch((e) => errorRef.current(e));
      }
    };
    window.addEventListener("focus", focus);
    return () => window.removeEventListener("focus", focus);
  }, [pid]);
  async function action(fn: () => Promise<void>) {
    if (saving.current) return;
    saving.current = true;
    refreshEpoch.current++;
    listEpoch.current++;
    setBusy(true);
    setNotice("");
    try {
      await fn();
      setUnknown(!!sessionStorage.getItem("pvi.pending"));
    } catch (e) {
      if (!sessionStorage.getItem("pvi.pending"))
        sessionStorage.removeItem("pvi.annotation.score");
      reportError(e);
      if ((e as APIError).status === 409) await refresh().catch(reportError);
    } finally {
      saving.current = false;
      setBusy(false);
    }
  }
  async function save(decision: "GRADE" | "SKIP", grade: number | null = null) {
    const selected = current.current;
    if (
      !selected ||
      unknown ||
      !project?.available_actions.annotate.allowed ||
      selected.review_status !== "ACCEPTED" ||
      (decision === "GRADE" && !ready)
    )
      return;
    await action(async () => {
      const path = selected.current_effective_event_id
        ? `${base}/events/${selected.current_effective_event_id}/correct`
        : `${base}/items/${selected.item_id}/judgments`;
      const body = {
        expected_item_revision: selected.revision,
        decision,
        grade,
        skip_reason:
          decision === "SKIP"
            ? selected.availability === "AVAILABLE"
              ? "UNCERTAIN"
              : "IMAGE_UNAVAILABLE"
            : null,
        preview_kind: ready ? "THUMBNAIL" : "NONE",
        view_session_id: sessionId,
      };
      sessionStorage.setItem(
        "pvi.annotation.score",
        JSON.stringify({ path, body }),
      );
      const result = await mutate<{
        event_id: string;
        item: Item;
        next_item_id: string | null;
      }>(path, body);
      sessionStorage.removeItem("pvi.annotation.score");
      setLast({
        event: result.event_id,
        item: selected.item_id,
        revision: result.item.revision,
      });
      setItem(result.item);
      setNotice("已保存到本机");
      await refresh();
      if (autoNext && result.next_item_id) await openItem(result.next_item_id);
      else if (!result.next_item_id)
        setNotice("已保存；当前查询没有未判断项，可复查跳过项或选择下一查询。");
    });
  }
  useEffect(() => {
    const node = scoringLayout.current;
    if (!node) return;
    const observer = new IntersectionObserver(
      ([entry]) => {
        scoringVisible.current =
          entry.isIntersecting && entry.intersectionRatio >= 0.25;
      },
      { threshold: [0, 0.25] },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [pid, item?.item_id]);
  const saveRef = useRef(save);
  saveRef.current = save;
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (
        !scoringVisible.current ||
        (e.target instanceof HTMLElement &&
          !!e.target.closest(".annotation-workbench")) ||
        e.repeat ||
        e.isComposing ||
        e.ctrlKey ||
        e.altKey ||
        e.metaKey ||
        zoom ||
        feedback ||
        e.target instanceof HTMLInputElement ||
        e.target instanceof HTMLTextAreaElement ||
        e.target instanceof HTMLSelectElement
      )
        return;
      if (!["0", "1", "2", "x", "X"].includes(e.key) || down.current) return;
      down.current = true;
      e.preventDefault();
      void saveRef.current(
        e.key.toLowerCase() === "x" ? "SKIP" : "GRADE",
        e.key.toLowerCase() === "x" ? null : Number(e.key),
      );
    };
    const up = () => {
      down.current = false;
    };
    window.addEventListener("keydown", key);
    window.addEventListener("keyup", up);
    return () => {
      window.removeEventListener("keydown", key);
      window.removeEventListener("keyup", up);
    };
  }, [zoom, feedback]);
  async function retract(event: string, iid: string, revision: number) {
    await action(async () => {
      await mutate(`${base}/events/${event}/retract`, {
        expected_item_revision: revision,
      });
      setLast(null);
      setEvents([]);
      await refresh();
      await openItem(iid);
      setNotice("已撤销，历史记录保留");
    });
  }
  async function chooseQuery(qid: string) {
    if (busy) return;
    setQueryId(qid);
    qref.current = qid;
    setFilter("");
    filterRef.current = "";
    const rows = await loadItems(qid, null, "");
    if (rows[0]) await openItem(rows[0].item_id);
    else setItem(null);
  }
  if (unavailable)
    return (
      <section className="panel">
        <h2>标注功能未启用</h2>
        <p>
          历史记录保留在本机。请在本地配置启用 evaluation_annotation
          后重启；图库与搜索仍可使用。
        </p>
      </section>
    );
  const editable = project?.available_actions.annotate.allowed && !unknown;
  return (
    <section className="annotation-page">
      <p className="muted">
        相关性不是个人喜好。判断即时保存到本机；开发报告不代表发布通过，封存标注未开放。
      </p>
      {notice && (
        <div className="notice" role="status">
          {notice}
        </div>
      )}
      {unknown && (
        <div className="notice" role="alert">
          上次操作结果待确认，先查证再继续。
          <button
            disabled={busy}
            onClick={() =>
              action(async () => {
                const path = pendingPath();
                const result = await resolvePending();
                setNotFound(result.state === "NOT_FOUND");
                setUnknown(result.state === "NOT_FOUND");
                if (result.state !== "NOT_FOUND") {
                  acknowledge(path);
                  await refresh(true);
                  setNotice("已查证保存结果");
                } else
                  setNotice(
                    "尚未查到回执，不代表没有提交。可同键重试评分，或重新填写问题后显式提交。",
                  );
              })
            }
          >
            查证保存结果
          </button>
          {notFound && sessionStorage.getItem("pvi.annotation.score") && (
            <button
              onClick={() =>
                action(async () => {
                  const saved = JSON.parse(
                    sessionStorage.getItem("pvi.annotation.score")!,
                  );
                  await mutate(saved.path, saved.body);
                  sessionStorage.removeItem("pvi.annotation.score");
                  setUnknown(false);
                  await refresh(true);
                  setNotice("已保存");
                })
              }
            >
              同键重试评分
            </button>
          )}
          {notFound &&
            !pendingWrite.current &&
            sessionStorage.getItem("pvi.annotation.opmeta") && (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  void action(async () => {
                    const meta = JSON.parse(
                      sessionStorage.getItem("pvi.annotation.opmeta")!,
                    );
                    await sendMutation(meta.path, {
                      ...meta.safe,
                      ...recoveryText,
                    });
                    acknowledge(meta.path);
                    setUnknown(false);
                    setRecoveryText({});
                    await refresh(true);
                    setNotice("原提交已确认保存");
                  });
                }}
              >
                <p>
                  页面刷新后原文字未保留。请重填原始内容，同键重试；内容不同会拒绝，不会覆盖。
                </p>
                {JSON.parse(
                  sessionStorage.getItem("pvi.annotation.opmeta")!,
                ).fields.map((field: string) => (
                  <label key={field}>
                    {{
                      name: "项目名称",
                      text: "查询或补充内容",
                      description: "问题说明",
                      resolution: "处理说明",
                      note: "审核备注",
                    }[field] || "原始文字"}
                    <textarea
                      value={recoveryText[field] || ""}
                      onChange={(e) =>
                        setRecoveryText((old) => ({
                          ...old,
                          [field]: e.target.value,
                        }))
                      }
                    />
                  </label>
                ))}
                <button disabled={busy}>重试原始提交</button>
              </form>
            )}
          {notFound && pendingWrite.current && (
            <button
              disabled={busy}
              onClick={() =>
                action(async () => {
                  const pending = pendingWrite.current!;
                  await sendMutation(pending.path, pending.body);
                  acknowledge(pending.path);
                  setUnknown(false);
                  setQueryText("");
                  setDescription("");
                  setIssueNotes({});
                  setFeedback(false);
                  await refresh(true);
                  setNotice("原提交已确认保存");
                })
              }
            >
              重试原提交
            </button>
          )}
          {notFound &&
            !sessionStorage.getItem("pvi.annotation.score") &&
            JSON.parse(
              sessionStorage.getItem("pvi.pending") || "{}",
            ).path?.endsWith("/issues") && (
              <button
                onClick={() => {
                  if (
                    confirm(
                      "原提交仍可能成功。将保留原问题 ID，通过冲突检查防止重复；请重新填写未确认文字。",
                    )
                  ) {
                    sessionStorage.removeItem("pvi.pending");
                    setUnknown(false);
                    const saved =
                      JSON.parse(
                        sessionStorage.getItem("pvi.annotation.opmeta") || "{}",
                      ).safe || {};
                    setFeedbackTarget({
                      query_version: saved.query_version || null,
                      asset_id: saved.asset_id || null,
                      item_id: saved.skip?.item_id || null,
                      revision: saved.skip?.expected_item_revision || 0,
                      state: saved.skip ? "UNJUDGED" : "UNKNOWN",
                      query_text: "恢复原问题上下文",
                    });
                    setSkipIssue(!!saved.skip);
                    setFeedback(true);
                  }
                }}
              >
                重新填写未确认问题
              </button>
            )}
        </div>
      )}
      {!pid ? (
        <>
          <form
            className="panel"
            onSubmit={(e) => {
              e.preventDefault();
              void action(async () => {
                const template = templates.find(
                  (t) => t.template_id === templateId,
                );
                const source = template
                  ? {
                      template_id: template.template_id,
                      template_version: template.template_version,
                    }
                  : {
                      library_ids: [libraryId],
                      count,
                      accept_small_pool: small,
                    };
                const result = await mutate<{ project_id: string }>(API, {
                  name,
                  source,
                });
                navigate(`annotations/${result.project_id}`);
              });
            }}
          >
            <h2>创建标注项目</h2>
            <label>
              项目名称
              <input
                aria-label="标注项目名称"
                disabled={busy || unknown}
                required
                maxLength={100}
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <label>
              基准模板
              <select
                aria-label="标注模板"
                disabled={busy || unknown}
                value={templateId}
                onChange={(e) => setTemplateId(e.target.value)}
              >
                <option value="">从图库抽取</option>
                {templates.map((t) => (
                  <option key={t.template_id} value={t.template_id}>
                    {t.name} · {t.asset_count} 张
                  </option>
                ))}
              </select>
            </label>
            {!templateId && (
              <>
                <label>
                  图库
                  <select
                    aria-label="标注图库"
                    disabled={busy || unknown}
                    value={libraryId}
                    required
                    onChange={(e) => setLibraryId(e.target.value)}
                  >
                    <option value="">请选择</option>
                    {libraries
                      .filter((l) => l.enabled)
                      .map((l) => (
                        <option key={l.library_id} value={l.library_id}>
                          {l.display_name}
                        </option>
                      ))}
                  </select>
                </label>
                <label>
                  图片数量
                  <input
                    aria-label="标注图片数量"
                    disabled={busy || unknown}
                    type="number"
                    min={1}
                    max={500}
                    value={count}
                    onChange={(e) => setCount(Number(e.target.value))}
                  />
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={small}
                    onChange={(e) => setSmall(e.target.checked)}
                  />
                  图库不足时接受实际小池（不代表满足发布规模）
                </label>
              </>
            )}
            <button
              className="primary"
              disabled={busy || unknown || (feedback && !!description)}
            >
              准备项目
            </button>
          </form>
          <h2>已有项目</h2>
          {projectCursor && (
            <button
              disabled={busy}
              onClick={() => {
                void request<Page<Project>>(
                  `${API}?limit=200&cursor=${encodeURIComponent(projectCursor)}`,
                )
                  .then((r) => {
                    setProjects((old) => [
                      ...old,
                      ...r.items.filter(
                        (p) => !old.some((o) => o.project_id === p.project_id),
                      ),
                    ]);
                    setProjectCursor(r.next_cursor);
                  })
                  .catch(reportError);
              }}
            >
              加载更多项目
            </button>
          )}
          {projects.length === 0 && <p>尚无标注项目。</p>}
          {projects.map((p) => (
            <button
              className="annotation-project"
              key={p.project_id}
              onClick={() => navigate(`annotations/${p.project_id}`)}
            >
              <strong>{p.name}</strong>
              <span>
                {names[p.state]} ·{" "}
                {p.progress.total
                  ? `已评分 ${p.progress.graded}/${p.progress.total}`
                  : "请先审核查询"}{" "}
                · 跳过 {p.progress.skipped} · 问题 {p.open_issues}
              </span>
            </button>
          ))}
        </>
      ) : !project ? (
        <p>正在读取项目…</p>
      ) : (
        <>
          <div className="toolbar">
            <button
              disabled={busy}
              onClick={() => {
                if (!dirty || confirm("丢弃未提交文字并返回？"))
                  navigate("annotations");
              }}
            >
              返回标注项目
            </button>
            <h2>{project.name}</h2>
            <span>{names[project.state]}</span>
            <span>
              {project.pool_count} 张 · 已评分 {project.progress.graded}/
              {project.progress.total} · 跳过 {project.progress.skipped} ·
              不可用 {project.progress.blocked}
            </span>
          </div>
          <div className="toolbar">
            {project.available_actions.activate.allowed && (
              <button
                disabled={busy || unknown || (feedback && !!description)}
                onClick={() =>
                  action(async () => {
                    await mutate(base + "/activate", {
                      expected_revision: project.revision,
                      pool_hash: project.pool_hash,
                      query_set_hash: project.query_set_hash,
                      protocol_version: project.protocol_version,
                    });
                    await refresh();
                    setNotice("方案已确认，同版本试标结果已保留");
                  })
                }
              >
                确认方案并开始正式标注
              </button>
            )}
            {project.state === "PREPARE_FAILED" && (
              <button
                disabled={busy}
                onClick={() =>
                  action(async () => {
                    await mutate(base + "/retry-prepare", {
                      expected_revision: project.revision,
                    });
                    await refresh();
                  })
                }
              >
                重试准备
              </button>
            )}
            {project.state === "PREPARING" ? (
              <>
                <p>等待 worker 完成预览核验，可离开后继续。</p>
                <button
                  disabled={busy}
                  onClick={() =>
                    action(async () => {
                      await mutate(`/api/jobs/${project.job_id}/cancel`);
                      await refresh();
                    })
                  }
                >
                  取消准备
                </button>
              </>
            ) : (
              <button
                disabled={busy || unknown || (feedback && !!description)}
                onClick={() =>
                  action(async () => {
                    await mutate(
                      base +
                        (project.state === "ARCHIVED"
                          ? "/restore"
                          : "/archive"),
                      { expected_revision: project.revision },
                    );
                    await refresh();
                  })
                }
              >
                {project.state === "ARCHIVED" ? "恢复项目" : "归档项目"}
              </button>
            )}
            {!["PREPARING", "PREPARE_FAILED"].includes(project.state) && (
              <button
                disabled={busy || unknown || (feedback && !!description)}
                onClick={() =>
                  action(async () => {
                    const result = await mutate<{ project_id: string }>(
                      base + "/clone",
                      {
                        expected_revision: project.revision,
                        name: project.name.slice(0, 90) + "（修订）",
                      },
                    );
                    navigate(`annotations/${result.project_id}`);
                  })
                }
              >
                复制为新草案（不复制判断）
              </button>
            )}
          </div>
          {!["PREPARING", "PREPARE_FAILED"].includes(project.state) && (
            <>
              <details className="panel" open={project.state === "DRAFT"}>
                <summary>
                  查询审核与维护（{project.query_counts.PENDING} 条待审核）
                </summary>
                {queries.map((q) => (
                  <div className="library-row" key={q.query_version}>
                    <span>
                      {q.text} · {q.language} · {names[q.review_status]}
                    </span>
                    {project.state === "DRAFT" && (
                      <div>
                        <button
                          disabled={
                            busy || unknown || (feedback && !!description)
                          }
                          onClick={() =>
                            action(async () => {
                              await mutate(
                                `${base}/queries/${q.query_version}/review`,
                                {
                                  expected_query_revision: q.revision,
                                  decision: "ACCEPT",
                                },
                              );
                              await refresh();
                            })
                          }
                        >
                          接受查询
                        </button>
                        <button
                          disabled={
                            busy || unknown || (feedback && !!description)
                          }
                          onClick={() =>
                            action(async () => {
                              await mutate(
                                `${base}/queries/${q.query_version}/review`,
                                {
                                  expected_query_revision: q.revision,
                                  decision: "REJECT",
                                },
                              );
                              await refresh();
                            })
                          }
                        >
                          拒绝查询
                        </button>
                        <button
                          disabled={busy}
                          onClick={() => {
                            setEditing(q);
                            setQueryText(q.text);
                            setLanguage(q.language);
                            setCategory(q.category);
                            setIntent(q.intent_id);
                          }}
                        >
                          修订查询
                        </button>
                      </div>
                    )}
                  </div>
                ))}
                {project.state === "DRAFT" && (
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      void action(async () => {
                        await mutate(
                          base +
                            "/queries" +
                            (editing ? `/${editing.query_version}/revise` : ""),
                          {
                            text: queryText,
                            language,
                            category,
                            intent_id: intent || crypto.randomUUID(),
                            ...(editing
                              ? { expected_query_revision: editing.revision }
                              : {}),
                          },
                        );
                        setQueryText("");
                        setIntent("");
                        setEditing(null);
                        await refresh();
                      });
                    }}
                  >
                    <label>
                      查询描述
                      <input
                        aria-label="查询描述"
                        disabled={busy || unknown}
                        required
                        maxLength={500}
                        value={queryText}
                        onChange={(e) => setQueryText(e.target.value)}
                      />
                    </label>
                    <label>
                      同义查询分组（选填）
                      <select
                        aria-label="同义查询分组"
                        disabled={busy || unknown}
                        value={intent}
                        onChange={(e) => setIntent(e.target.value)}
                      >
                        <option value="">新建独立意图</option>
                        {queries
                          .filter(
                            (q, i, all) =>
                              all.findIndex(
                                (other) => other.intent_id === q.intent_id,
                              ) === i,
                          )
                          .map((q) => (
                            <option key={q.intent_id} value={q.intent_id}>
                              与“{q.text}”同义
                            </option>
                          ))}
                      </select>
                    </label>
                    <select
                      aria-label="查询语言"
                      disabled={busy || unknown}
                      value={language}
                      onChange={(e) => setLanguage(e.target.value)}
                    >
                      <option value="zh">中文</option>
                      <option value="en">English</option>
                    </select>
                    <select
                      aria-label="查询类别"
                      disabled={busy || unknown}
                      value={category}
                      onChange={(e) => setCategory(e.target.value)}
                    >
                      {[
                        "COLOR",
                        "SCENE",
                        "COMPOSITION",
                        "CHARACTER",
                        "OTHER",
                      ].map((c) => (
                        <option key={c} value={c}>
                          {names[c] || c}
                        </option>
                      ))}
                    </select>
                    <button
                      disabled={busy || unknown || (feedback && !!description)}
                    >
                      {editing ? "保存新查询版本" : "添加查询"}
                    </button>
                    {editing && (
                      <button
                        type="button"
                        onClick={() => {
                          setEditing(null);
                          setQueryText("");
                          setIntent("");
                        }}
                      >
                        取消修订
                      </button>
                    )}
                  </form>
                )}
              </details>
              <div className="toolbar">
                <label>
                  当前查询
                  <select
                    aria-label="当前标注查询"
                    value={queryId}
                    disabled={busy || unknown || (feedback && !!description)}
                    onChange={(e) => {
                      const selected = e.target.value;
                      void action(() => chooseQuery(selected));
                    }}
                  >
                    <option value="">请选择查询</option>
                    {queries.map((q) => (
                      <option key={q.query_version} value={q.query_version}>
                        {q.text} · {names[q.review_status]}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  筛选
                  <select
                    aria-label="标注状态筛选"
                    value={filter}
                    disabled={busy}
                    onChange={(e) => {
                      setFilter(e.target.value);
                      filterRef.current = e.target.value;
                      void loadItems(queryId, null, e.target.value).catch(
                        reportError,
                      );
                    }}
                  >
                    <option value="">全部</option>
                    <option value="UNJUDGED">未判断</option>
                    <option value="SKIPPED">已跳过</option>
                    <option value="GRADED">已评分</option>
                  </select>
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={autoNext}
                    onChange={(e) => setAutoNext(e.target.checked)}
                  />
                  保存后前往下一项
                </label>
              </div>
              <div className="annotation-layout" ref={scoringLayout}>
                <div className="annotation-queue">
                  {items.map((i) => (
                    <button
                      disabled={busy || unknown || (feedback && !!description)}
                      className={item?.item_id === i.item_id ? "active" : ""}
                      key={i.item_id}
                      onClick={() => {
                        void action(() => openItem(i.item_id));
                      }}
                    >
                      {i.availability === "AVAILABLE" && (
                        <span className="annotation-mini">
                          <PrivateImage assetId={i.asset_id} alt="" />
                        </span>
                      )}
                      图片 {i.ordinal + 1} · {names[i.state]}
                      {i.grade !== null ? ` ${i.grade}` : ""}
                    </button>
                  ))}
                  {cursor && (
                    <button
                      disabled={busy}
                      onClick={() => {
                        void loadItems(queryId, cursor).catch(reportError);
                      }}
                    >
                      加载更多标注项
                    </button>
                  )}
                </div>
                <div>
                  {item ? (
                    <>
                      <h3 tabIndex={-1}>{item.query_text}</h3>
                      <p>
                        0 不相关 · 1 部分相关 · 2 明确相关；不确定请跳过。当前：
                        {names[item.state]} {item.grade ?? ""}
                      </p>
                      {item.availability === "AVAILABLE" ? (
                        <button
                          className="annotation-preview"
                          onClick={() => setZoom(true)}
                          aria-label="放大查看标注图片"
                        >
                          <PrivateImage
                            key={`${item.item_id}:${previewVersion}`}
                            assetId={item.asset_id}
                            alt={`标注图片 ${item.ordinal + 1}`}
                            onReady={setReady}
                          />
                        </button>
                      ) : (
                        <div className="empty">
                          图片当前不可用，不能评分；可跳过或反馈问题。
                        </div>
                      )}
                      <div className="toolbar annotation-score">
                        {[0, 1, 2].map((g) => (
                          <button
                            key={g}
                            disabled={
                              busy ||
                              !ready ||
                              feedback ||
                              !editable ||
                              item.review_status !== "ACCEPTED"
                            }
                            onClick={(e) => {
                              if (e.detail <= 1) void save("GRADE", g);
                            }}
                          >
                            {g} · {["不相关", "部分相关", "明确相关"][g]}
                          </button>
                        ))}
                        <button
                          disabled={
                            busy ||
                            !editable ||
                            item.review_status !== "ACCEPTED"
                          }
                          onClick={(e) => {
                            if (e.detail <= 1) void save("SKIP");
                          }}
                        >
                          跳过 / 不确定
                        </button>
                      </div>
                      {item.review_status !== "ACCEPTED" && (
                        <p>请先接受当前查询，再开始试标。</p>
                      )}
                      <div className="toolbar">
                        <button
                          disabled={busy || !last || !editable}
                          onClick={() => {
                            if (last)
                              void retract(
                                last.event,
                                last.item,
                                last.revision,
                              );
                          }}
                        >
                          撤销上一条
                        </button>
                        <button
                          disabled={busy}
                          onClick={() => {
                            void request<Page<Event>>(
                              `${base}/items/${item.item_id}/history`,
                            )
                              .then((r) => {
                                setEvents(r.items);
                                setHistoryCursor(r.next_cursor);
                              })
                              .catch(reportError);
                          }}
                        >
                          查看本项历史
                        </button>
                        <button
                          disabled={busy || !editable}
                          onClick={() => {
                            beginFeedback();
                          }}
                        >
                          报告问题
                        </button>
                      </div>
                      {historyCursor && (
                        <button
                          disabled={busy}
                          onClick={() => {
                            void request<Page<Event>>(
                              `${base}/items/${item.item_id}/history?cursor=${encodeURIComponent(historyCursor)}`,
                            )
                              .then((r) => {
                                setEvents((old) => [...old, ...r.items]);
                                setHistoryCursor(r.next_cursor);
                              })
                              .catch(reportError);
                          }}
                        >
                          加载更早历史
                        </button>
                      )}
                      {events.map((e) => (
                        <div className="library-row" key={e.event_id}>
                          <span>
                            {names[e.kind] || e.kind} ·{" "}
                            {e.grade ??
                              (e.decision ? names[e.decision] : "撤销")}{" "}
                            · {new Date(e.created_at).toLocaleString()}
                          </span>
                          {item.current_effective_event_id === e.event_id && (
                            <button
                              disabled={busy || !editable}
                              onClick={() => {
                                void retract(
                                  e.event_id,
                                  item.item_id,
                                  item.revision,
                                );
                              }}
                            >
                              撤销此有效判断
                            </button>
                          )}
                        </div>
                      ))}
                    </>
                  ) : (
                    <p>选择查询与图片开始标注。</p>
                  )}
                </div>
              </div>
              {feedback && (
                <form
                  className="panel"
                  onSubmit={(e) => {
                    e.preventDefault();
                    void action(async () => {
                      await mutate(base + "/issues", {
                        issue_id: issueIdentity,
                        type: issueType,
                        description,
                        query_version: feedbackTarget?.query_version || null,
                        asset_id: feedbackTarget?.asset_id || null,
                        ...(skipIssue && feedbackTarget?.item_id
                          ? {
                              skip: {
                                item_id: feedbackTarget.item_id,
                                expected_item_revision: feedbackTarget.revision,
                              },
                            }
                          : {}),
                      });
                      setDescription("");
                      setFeedback(false);
                      setSkipIssue(false);
                      sessionStorage.removeItem("pvi.annotation.issue_id");
                      setIssueIdentity(crypto.randomUUID());
                      await refresh();
                      setNotice("问题已保存到本机，可在下方跟踪处理");
                    });
                  }}
                >
                  <h3>报告问题</h3>
                  <p>对应查询：{feedbackTarget?.query_text}</p>
                  <select
                    aria-label="问题类型"
                    disabled={busy || unknown}
                    value={issueType}
                    onChange={(e) => setIssueType(e.target.value)}
                  >
                    {[
                      "QUERY_AMBIGUOUS",
                      "QUERY_NOT_USEFUL",
                      "TRANSLATION_MISMATCH",
                      "IMAGE_PROBLEM",
                      "OTHER",
                    ].map((t) => (
                      <option key={t} value={t}>
                        {names[t] || t}
                      </option>
                    ))}
                  </select>
                  <label>
                    问题说明
                    <textarea
                      aria-label="问题说明"
                      disabled={busy || unknown}
                      required
                      maxLength={2000}
                      value={description}
                      onChange={(e) => setDescription(e.target.value)}
                    />
                  </label>
                  <label>
                    <input
                      type="checkbox"
                      checked={skipIssue}
                      disabled={
                        !feedbackTarget?.item_id ||
                        feedbackTarget.state !== "UNJUDGED"
                      }
                      onChange={(e) => setSkipIssue(e.target.checked)}
                    />
                    同时跳过当前未判断项
                  </label>
                  <button disabled={busy || unknown}>保存问题</button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => {
                      if (!description || confirm("丢弃未提交的问题说明？")) {
                        setFeedback(false);
                        setDescription("");
                      }
                    }}
                  >
                    取消
                  </button>
                </form>
              )}
              <details id="annotation-issues" className="panel">
                <summary>问题反馈（{issues.length}）</summary>
                {issueCursor && (
                  <button
                    disabled={busy}
                    onClick={() => {
                      void request<Page<Issue>>(
                        `${base}/issues?limit=200&cursor=${encodeURIComponent(issueCursor)}`,
                      )
                        .then((r) => {
                          setIssues((old) => [...old, ...r.items]);
                          setIssueCursor(r.next_cursor);
                        })
                        .catch(reportError);
                    }}
                  >
                    加载更多问题
                  </button>
                )}
                {issues.length === 0 ? (
                  <p>暂无问题反馈。</p>
                ) : (
                  issues.map((i) => (
                    <div className="annotation-issue" key={i.issue_id}>
                      <strong>
                        {names[i.state]} · {names[i.type] || i.type}
                      </strong>
                      <p>{i.description}</p>
                      {i.resolution && <p>处理说明：{i.resolution}</p>}
                      <button
                        disabled={busy}
                        onClick={() => {
                          void request<Page<IssueAudit>>(
                            `${base}/issues/${i.issue_id}/history`,
                          )
                            .then((r) =>
                              setIssueHistories((old) => ({
                                ...old,
                                [i.issue_id]: r,
                              })),
                            )
                            .catch(reportError);
                        }}
                      >
                        处理历史
                      </button>
                      {issueHistories[i.issue_id]?.items.map((h) => (
                        <p key={h.event_seq}>
                          {(
                            {
                              CREATE: "创建",
                              COMMENT: "补充",
                              RESOLVE: "解决",
                              DISMISS: "忽略",
                              REOPEN: "重开",
                            } as Record<string, string>
                          )[h.data.action || ""] || "旧审计记录"}{" "}
                          ·{" "}
                          {h.data.resolution ||
                            h.data.text ||
                            h.data.description ||
                            "此旧记录未保存详细说明"}{" "}
                          · {new Date(h.created_at).toLocaleString()}
                        </p>
                      ))}
                      {issueHistories[i.issue_id]?.next_cursor && (
                        <button
                          onClick={() => {
                            void request<Page<IssueAudit>>(
                              `${base}/issues/${i.issue_id}/history?cursor=${encodeURIComponent(issueHistories[i.issue_id].next_cursor!)}`,
                            )
                              .then((r) =>
                                setIssueHistories((old) => ({
                                  ...old,
                                  [i.issue_id]: {
                                    ...r,
                                    items: [
                                      ...old[i.issue_id].items,
                                      ...r.items,
                                    ],
                                  },
                                })),
                              )
                              .catch(reportError);
                          }}
                        >
                          加载更早处理记录
                        </button>
                      )}

                      {i.comments.map((c) => (
                        <p key={c.comment_id}>补充：{c.text}</p>
                      ))}
                      {[
                        "QUERY_AMBIGUOUS",
                        "TRANSLATION_MISMATCH",
                        "QUERY_NOT_USEFUL",
                      ].includes(i.type) && (
                        <label>
                          查询语义结论
                          <select
                            aria-label={`语义结论 ${i.description}`}
                            disabled={busy || unknown}
                            value={
                              issueQueryResolution[i.issue_id] ??
                              i.query_resolution ??
                              ""
                            }
                            onChange={(e) =>
                              setIssueQueryResolution((old) => ({
                                ...old,
                                [i.issue_id]: e.target.value,
                              }))
                            }
                          >
                            <option value="">尚未明确（阻止冻结快照）</option>
                            <option value="CONFIRM_ORIGINAL">
                              确认原查询语义不变
                            </option>
                            <option value="REQUIRES_NEW_VERSION">
                              需要新查询版本
                            </option>
                          </select>
                        </label>
                      )}
                      <textarea
                        aria-label={`处理说明 ${i.description}`}
                        disabled={busy || unknown}
                        maxLength={2000}
                        value={issueNotes[i.issue_id] || ""}
                        onChange={(e) =>
                          setIssueNotes((old) => ({
                            ...old,
                            [i.issue_id]: e.target.value,
                          }))
                        }
                      />
                      <div className="toolbar">
                        {["COMMENT", "RESOLVE", "DISMISS", "REOPEN"].map(
                          (kind) => (
                            <button
                              key={kind}
                              disabled={
                                busy ||
                                !editable ||
                                !issueNotes[i.issue_id]?.trim()
                              }
                              onClick={() =>
                                action(async () => {
                                  await mutate(
                                    `${base}/issues/${i.issue_id}/${kind === "COMMENT" ? "comments" : "review"}`,
                                    {
                                      expected_issue_revision: i.revision,
                                      ...(kind === "COMMENT"
                                        ? { text: issueNotes[i.issue_id] }
                                        : {
                                            action: kind,
                                            resolution: issueNotes[i.issue_id],
                                            query_resolution:
                                              issueQueryResolution[
                                                i.issue_id
                                              ] ||
                                              i.query_resolution ||
                                              null,
                                          }),
                                    },
                                  );
                                  setIssueQueryResolution((old) => {
                                    const next = { ...old };
                                    delete next[i.issue_id];
                                    return next;
                                  });
                                  setIssueNotes((old) => ({
                                    ...old,
                                    [i.issue_id]: "",
                                  }));
                                  await refresh();
                                })
                              }
                            >
                              {
                                {
                                  COMMENT: "补充说明",
                                  RESOLVE: "解决",
                                  DISMISS: "忽略",
                                  REOPEN: "重开",
                                }[kind]
                              }
                            </button>
                          ),
                        )}
                      </div>
                    </div>
                  ))
                )}
              </details>
            </>
          )}
          {!["PREPARING", "PREPARE_FAILED"].includes(project.state) && (
            <WorkbenchPanel
              key={project.project_id}
              project={project}
              catalogKey={catalogKey}
              locked={busy || unknown}
              onBusyChange={handleWorkbenchBusy}
              onError={reportError}
              onChange={async () => {
                setUnknown(!!sessionStorage.getItem("pvi.pending"));
                await refresh();
              }}
            />
          )}
          {zoom && item && (
            <div className="backdrop">
              <div
                className="annotation-zoom"
                role="dialog"
                aria-modal="true"
                aria-label="查看标注图片"
              >
                <button autoFocus onClick={() => setZoom(false)}>
                  关闭大图
                </button>
                <ImageViewer
                  assetId={item.asset_id}
                  width={item.width}
                  height={item.height}
                  alt="仅查看，不提交评分"
                />
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}
