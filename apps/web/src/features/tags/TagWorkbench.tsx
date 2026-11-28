import { TreeEditor, type Node } from "../../shared/ConditionEditor";
import {
  allSources,
  queryFields,
  SourceScope,
  useSourceState,
  SourceState,
} from "../../shared/SourceScope";
import { useEffect, useRef, useState } from "react";
import {
  APIError,
  canonical,
  Asset,
  Library,
  mutate,
  request,
  resolvePending,
} from "../../shared/api";
import { PrivateImage } from "../../shared/PrivateImage";
import { LibraryScope } from "../../shared/LibraryScope";
type Concept = {
  concept_id: string;
  slug: string;
  display_name: string;
  type: string;
  aliases: string[];
};
type Model = {
  fingerprint: string;
  tagger_id: string;
  label_manifest_hash: string;
  categories: string[];
  default_thresholds: Record<string, number>;
};
type Vocab = {
  version: string;
  namespace: string;
  label_manifest_hash: string;
  mappings: Record<string, string>;
};
type Profile = {
  profile_id: string;
  fingerprint: string;
  vocabulary_version: string;
  active: boolean;
};
type State = {
  profile_id: string | null;
  projection_id: string | null;
  activation_revision: number;
  current: boolean;
  reason_code: string | null;
};
type Target =
  | { concept_id: string }
  | { namespace: string; raw_category: string; raw_tag: string };
type Event = {
  event_id: string;
  target_key: Target;
  action: string;
  revision: number;
  lane: string;
  target_event_id: string | null;
};
type Result = {
  label_scope: string;
  results: Asset[];
  next_cursor: string | null;
  count: number;
  unknown_count: number;
  canonical_text: string;
  projection_version: string;
};
type Pending = {
  path: string;
  body: Record<string, unknown> | null;
  kind: string;
};
const BOX = "pvi.tags.governance.pending";
export function TagWorkbench({
  libraries,
  catalogKey,
  onError,
  guard,
  assetId,
}: {
  assetId?: string;
  libraries: Library[];
  catalogKey: string;
  onError: (e: unknown) => void;
  guard: (fn: (() => boolean) | null) => void;
}) {
  const trackedJob = useRef<string | null>(null);
  const source = useSourceState(true, catalogKey, onError);
  const [prediction, setPrediction] = useState(allSources);
  const [jobView, setJobView] = useState<{
    job_id: string;
    state: string;
    error: { code: string; message: string } | null;
  } | null>(null);
  const [autoSettings, setAutoSettings] = useState<{
    revision: number;
    auto_process_new: boolean;
    expected_active_profile_id: string | null;
    request_available: boolean;
  } | null>(null);
  const [autoConfirm, setAutoConfirm] = useState<Record<
    string,
    unknown
  > | null>(null);
  const [concepts, setConcepts] = useState<Concept[]>([]),
    [models, setModels] = useState<Model[]>([]),
    [vocabs, setVocabs] = useState<Vocab[]>([]),
    [profiles, setProfiles] = useState<Profile[]>([]),
    [state, setState] = useState<State | null>(null);
  const [model, setModel] = useState(""),
    [vocab, setVocab] = useState(""),
    [profile, setProfile] = useState(""),
    [name, setName] = useState(""),
    [slug, setSlug] = useState(""),
    [ctype, setCtype] = useState("general");
  const [labels, setLabels] = useState<
      { label_id: string; name: string; category: string }[]
    >([]),
    [labelCursor, setLabelCursor] = useState<string | null>(null),
    [labelId, setLabelId] = useState(""),
    [conceptId, setConceptId] = useState(""),
    [mapping, setMapping] = useState<Record<string, string>>({});
  const [scope, setScope] = useState<string[]>([]),
    [labelScope, setLabelScope] = useState("EFFECTIVE"),
    [text, setText] = useState(""),
    [visual, setVisual] = useState(false),
    [tree, setTree] = useState<Node>({
      kind: "predicate",
      field: "raw_tag",
      value: "",
    });
  const [result, setResult] = useState<Result | null>(null),
    [submitted, setSubmitted] = useState<Record<string, unknown> | null>(null),
    [preview, setPreview] = useState<{
      selection_id: string;
      count: number;
      activation_revision: number;
      profile_id: string;
    } | null>(null),
    [partial, setPartial] = useState(false);
  const [detailReady, setDetailReady] = useState(false);
  const [inspectionProfile, setInspectionProfile] = useState("");
  const inspectionProfileRef = useRef("");
  const [resolvedProfile, setResolvedProfile] = useState<string | null>(null);
  const [rawDetail, setRawDetail] = useState(false);
  const [detailPaging, setDetailPaging] = useState(false);
  const [predictionCursor, setPredictionCursor] = useState<string | null>(null);
  const [message, setMessage] = useState(""),
    [busy, setBusy] = useState(false),
    [selected, setSelected] = useState<Asset | null>(null),
    [history, setHistory] = useState<Event[]>([]),
    [remapWarnings, setRemapWarnings] = useState<string[]>([]),
    [output, setOutput] = useState<
      { name: string; category: string; label_id: string; score: number }[]
    >([]);
  const [suggestions, setSuggestions] = useState<
      {
        candidate_id: string;
        display_label: string;
        canonical_value: string;
        field: string;
        match_count: number | null;
      }[]
    >([]),
    [suggestQ, setSuggestQ] = useState(""),
    [suggestField, setSuggestField] = useState("canonical"),
    [suggestScope, setSuggestScope] = useState("current_library"),
    [suggestCursor, setSuggestCursor] = useState<string | null>(null);
  const [pending, setPending] = useState<Pending | null>(() => {
    const p = JSON.parse(sessionStorage.getItem(BOX) || "null"),
      s = JSON.parse(sessionStorage.getItem("pvi.pending") || "null");
    return p && s?.path === p.path ? p : null;
  });
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const modelRef = useRef(model);
  modelRef.current = model;
  const projectionRef = useRef<string | null>(null),
    labelEpoch = useRef(0);
  const working = useRef(false),
    alive = useRef(true),
    reading = useRef(false),
    epoch = useRef(0),
    detailEpoch = useRef(0),
    suggestEpoch = useRef(0);
  const modelInfo = models.find((m) => m.fingerprint === model),
    vocabInfo = vocabs.find((v) => v.version === vocab);
  const locked = busy || !!pending;
  useEffect(() => {
    guard(() => {
      if (
        working.current ||
        (sessionStorage.getItem(BOX) && sessionStorage.getItem("pvi.pending"))
      ) {
        setMessage("请先完成或查证标签修改");
        return false;
      }
      return true;
    });
    return () => guard(null);
  }, [guard]);
  useEffect(
    () => () => {
      alive.current = false;
      epoch.current++;
      detailEpoch.current++;
      suggestEpoch.current++;
    },
    [],
  );
  useEffect(() => {
    setResult(null);
    setSelected(null);
    setPreview(null);
    detailEpoch.current++;
    suggestEpoch.current++;
    setSuggestions([]);
    setSuggestCursor(null);
  }, [catalogKey]);
  function fail(e: unknown) {
    if (!alive.current) return;
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    setMessage((e as Error).message);
    if (e instanceof APIError && [401, 403].includes(e.status)) {
      setSelected(null);
      setResult(null);
      setHistory([]);
      setRemapWarnings([]);
      setOutput([]);
    }
    onError(e);
  }
  async function all<T>(path: string): Promise<T[]> {
    let next: string | null = null;
    const values: T[] = [];
    do {
      const p: { items: T[]; next_cursor: string | null } = await request(
        path +
          (path.includes("?") ? "&" : "?") +
          "limit=200" +
          (next ? "&cursor=" + encodeURIComponent(next) : ""),
      );
      values.push(...p.items);
      next = p.next_cursor;
    } while (next && alive.current);
    return values;
  }
  async function refresh() {
    if (reading.current) return;
    reading.current = true;
    const ticket = ++epoch.current;
    try {
      const tracked = trackedJob.current;
      const [cs, ms, vs, ps, initialState, auto, job] = await Promise.all([
        all<Concept>("/api/tags/concepts"),
        all<Model>("/api/tags/predictors"),
        all<Vocab>("/api/tags/vocabularies"),
        all<Profile>("/api/tags/prediction-profiles"),
        request<State>("/api/tags/projection-state"),
        request<NonNullable<typeof autoSettings>>(
          "/api/tags/prediction-settings",
        ),
        tracked
          ? request<NonNullable<typeof jobView>>(`/api/jobs/${tracked}`)
          : Promise.resolve(null),
      ]);
      // A successful job and its publication commit together. Read the pointer
      // after observing success, never pair an older parallel read with it.
      const st =
        job?.state === "SUCCEEDED"
          ? await request<State>("/api/tags/projection-state")
          : initialState;
      const sourceState = await request<SourceState>(
        "/api/tags/source-set-state",
      );
      if (!alive.current || ticket !== epoch.current) return;
      source.adopt(sourceState);
      if (
        !st.current ||
        (projectionRef.current && projectionRef.current !== st.projection_id)
      )
        setResult(null);
      if (projectionRef.current !== st.projection_id) {
        detailEpoch.current++;
        setHistory([]);
        setOutput([]);
        setDetailReady(false);
        if (selectedRef.current)
          void inspect(
            selectedRef.current,
            inspectionProfileRef.current || st.profile_id,
          );
      }
      projectionRef.current = st.projection_id;
      setConcepts(cs);
      setModels(ms);
      setVocabs(vs);
      setProfiles(ps);
      setState(st);
      setAutoSettings(auto);
      if (tracked === trackedJob.current) setJobView(job);
      setModel((old) => old || ms[0]?.fingerprint || "");
      setProfile((old) => old || st.profile_id || ps[0]?.profile_id || "");
      setConceptId((old) => old || cs[0]?.concept_id || "");
    } finally {
      reading.current = false;
    }
  }
  useEffect(() => {
    void refresh().catch(fail);
    const timer = setInterval(() => {
      if (!working.current && !sessionStorage.getItem("pvi.pending"))
        void refresh().catch(fail);
    }, 2500);
    return () => clearInterval(timer);
  }, []);
  useEffect(() => {
    const v = vocabs.find(
      (v) => v.label_manifest_hash === modelInfo?.label_manifest_hash,
    );
    setVocab(v?.version || "");
    setMapping(v?.mappings || {});
    labelEpoch.current++;
    setLabels([]);
    setLabelCursor(null);
    setLabelId("");
    if (model) void loadLabels();
  }, [model]);
  async function loadLabels(cursor: string | null = null) {
    const selectedModel = model,
      ticket = ++labelEpoch.current;
    try {
      const p = await request<{
        items: typeof labels;
        next_cursor: string | null;
      }>(
        `/api/tags/predictors/${model}/labels?limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (
        alive.current &&
        selectedModel === modelRef.current &&
        ticket === labelEpoch.current
      ) {
        setLabels((old) => (cursor ? [...old, ...p.items] : p.items));
        setLabelCursor(p.next_cursor);
        setLabelId((old) => old || p.items[0]?.label_id || "");
      }
    } catch (e) {
      fail(e);
    }
  }
  useEffect(() => {
    let cancelled = false;
    if (assetId)
      void request<Asset>(`/api/assets/${assetId}`)
        .then((a) => {
          if (alive.current && !cancelled) void inspect(a);
        })
        .catch((e) => {
          if (!cancelled) fail(e);
        });
    return () => {
      cancelled = true;
    };
  }, [assetId, catalogKey]);
  function trackReceipt(value: unknown) {
    if (!value || typeof value !== "object") return;
    const receipt = value as { job_id?: string; rebuild?: { job_id?: string } };
    const id = receipt.job_id || receipt.rebuild?.job_id;
    if (typeof id === "string") {
      trackedJob.current = id;
      setJobView({ job_id: id, state: "QUEUED", error: null });
    }
  }
  function conceptBody() {
    return {
      canonical_name: name,
      slug: slug || null,
      type: ctype,
      aliases: [],
    };
  }
  async function perform(
    path: string,
    body: Record<string, unknown>,
    kind = "ids",
  ) {
    if (working.current) return;
    if (sessionStorage.getItem("pvi.pending") && !pending) {
      setMessage("请先查证上次修改");
      return;
    }
    working.current = true;
    epoch.current++;
    setBusy(true);
    let confirmed = false;
    const saved = { path, body: kind === "concept" ? null : body, kind };
    try {
      sessionStorage.setItem(BOX, JSON.stringify(saved));
      const r = await mutate<{ profile_id?: string; version?: string }>(
        path,
        body,
      );
      confirmed = true;
      trackReceipt(r);
      setState((old) => (old ? { ...old, current: false } : old));
      sessionStorage.removeItem(BOX);
      setPending(null);
      setPreview(null);
      setAutoConfirm(null);
      if (r.profile_id) setProfile(r.profile_id);
      if (r.version) setVocab(r.version);
      await refresh();
      if (selected) await inspect(selected);
      setMessage("修改已保存；检索生效以投影状态为准。");
    } catch (e) {
      if (sessionStorage.getItem("pvi.pending")) setPending(saved);
      else {
        sessionStorage.removeItem(BOX);
        setPending(null);
      }
      if (confirmed && !(e instanceof APIError && e.status === 401))
        setMessage("修改已确认，视图刷新失败，请重新读取。");
      else fail(e);
    } finally {
      working.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function publishPreview() {
    if (working.current) return;
    working.current = true;
    setBusy(true);
    try {
      const p = await request<{
        selection_id: string;
        count: number;
        activation_revision: number;
        profile_id: string;
      }>("/api/tags/predictions/preview-selection", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          purpose: "ACTIVATE",
          profile_id: profile,
          library_scope: {
            mode: scope.length ? "FIXED_IDS" : "ALL_ENABLED",
            ids: scope,
          },
          include_hidden: false,
        }),
      });
      if (alive.current) {
        setPreview({
          ...p,
          activation_revision: state!.activation_revision,
          profile_id: profile,
        });
        setPartial(false);
      }
    } catch (e) {
      fail(e);
    } finally {
      working.current = false;
      setBusy(false);
    }
  }
  async function search(cursor: string | null = null) {
    if (working.current) return;
    working.current = true;
    setBusy(true);
    const ticket = ++epoch.current;
    try {
      let body = submitted;
      if (!cursor) {
        const normalized = await request<{ canonical_text: string }>(
          "/api/query/normalize",
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              ...queryFields(labelScope, prediction, source.modern),
              ...(visual
                ? {
                    expression: {
                      ast_version: 1,
                      tag_source: null,
                      root: tree,
                    },
                  }
                : { text }),
            }),
          },
        );
        body = {
          tag_query: normalized.canonical_text,
          ...queryFields(labelScope, prediction, source.modern),
          library_ids: scope,
          include_hidden: false,
          top_k: 20,
        };
        setSubmitted(body);
      }
      const r = await request<Result>("/api/search/tags", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...body, cursor }),
      });
      if (alive.current && ticket === epoch.current) {
        setResult((old) =>
          cursor && old ? { ...r, results: [...old.results, ...r.results] } : r,
        );
        setMessage("结果对应上次已应用条件；修改草稿后请重新搜索。");
      }
    } catch (e) {
      setResult(null);
      fail(e);
    } finally {
      working.current = false;
      setBusy(false);
    }
  }
  async function inspect(
    asset: Asset,
    profileId = inspectionProfileRef.current || state?.profile_id,
  ) {
    const rawMode = Boolean(inspectionProfileRef.current);
    const ticket = ++detailEpoch.current;
    setSelected(asset);
    setDetailPaging(false);
    setResolvedProfile(profileId || null);
    setRawDetail(rawMode);
    setDetailReady(false);
    setPredictionCursor(null);
    setOutput([]);
    setHistory([]);
    setRemapWarnings([]);
    try {
      const [hs, raw] = await Promise.all([
        all<Event>(`/api/tags/corrections?asset_id=${asset.asset_id}`),
        request<{
          predicted: typeof output;
          next_cursor: string | null;
          partition_cursors?: { predicted: string | null };
          warnings?: {
            code: string;
            target_key: { raw_tag?: string };
            concept_id: string;
          }[];
          effective_predictions?:
            | {
                raw_tag: string;
                category: string;
                label_id: string;
                score: number;
              }[]
            | null;
        }>(
          `/api/assets/${asset.asset_id}/tags${profileId ? `?profile_id=${profileId}` : ""}`,
        ),
      ]);
      if (alive.current && ticket === detailEpoch.current) {
        setHistory(hs);
        setPredictionCursor(
          rawMode ? raw.next_cursor : raw.partition_cursors?.predicted || null,
        );
        setDetailReady(true);
        setRemapWarnings(
          (raw.warnings || [])
            .filter((w) => w.code === "RAW_TARGET_REMAPPED")
            .map((w) => w.target_key.raw_tag || w.concept_id),
        );
        setOutput(
          rawMode
            ? raw.predicted
            : raw.effective_predictions?.map((t) => ({
                ...t,
                name: t.raw_tag,
              })) || [],
        );
      }
    } catch (e) {
      if (ticket === detailEpoch.current) fail(e);
    }
  }
  const effectiveEvents = new Map<string, Event[]>();
  for (const event of history) {
    const key = canonical(event.target_key) + ":" + event.lane;
    const stack = effectiveEvents.get(key) || [];
    if (event.action === "RETRACT") stack.pop();
    else stack.push(event);
    effectiveEvents.set(key, stack);
  }
  const retractable = new Set(
    [...effectiveEvents.values()].flatMap((stack) =>
      stack.length ? [stack[stack.length - 1].event_id] : [],
    ),
  );
  function revision(target: Target) {
    return Math.max(
      0,
      ...history
        .filter((e) => canonical(e.target_key) === canonical(target))
        .map((e) => e.revision),
    );
  }
  async function suggest(cursor: string | null = null) {
    const ticket = ++suggestEpoch.current;
    try {
      const p = await request<{
        items: typeof suggestions;
        next_cursor: string | null;
      }>("/api/query/suggestions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          field: suggestField,
          q: suggestQ,
          scope: suggestScope,
          context: { library_ids: scope, include_hidden: false },
          ...queryFields(labelScope, prediction, source.modern),
          cursor,
        }),
      });
      if (ticket === suggestEpoch.current && alive.current) {
        setSuggestions((old) => (cursor ? [...old, ...p.items] : p.items));
        setSuggestCursor(p.next_cursor);
      }
    } catch (e) {
      if (ticket === suggestEpoch.current) fail(e);
    }
  }
  function correct(target: Target, action: string, eventId?: string) {
    if (selected && detailReady)
      void perform("/api/tags/corrections", {
        asset_id: selected.asset_id,
        target_key: target,
        action,
        expected_target_revision: revision(target),
        ...(eventId ? { target_event_id: eventId } : {}),
      });
  }
  const publicationPending =
    !!jobView && !["SUCCEEDED", "FAILED", "CANCELLED"].includes(jobView.state);
  return (
    <section className="tag-workbench" aria-label="有效标签工作台">
      <h2>有效标签与少量纠错</h2>
      <p>
        自动预测可直接检索，人工仅按需纠错。智能相册与混合排序在后续阶段接入。
      </p>
      {message && <p role="status">{message}</p>}
      <p role="status">
        {publicationPending
          ? "最新投影任务正在发布；当前版本暂供旧条件读取"
          : state?.current
            ? "投影已生效"
            : "投影未就绪或正在重建"}{" "}
        · 版本 {state?.projection_id?.slice(0, 8) || "无"}
      </p>
      <p>当前生效草案：{state?.profile_id?.slice(0, 8) || "仅人工确认标签"}</p>
      {jobView && (
        <p role="status" data-projection-job={jobView.job_id}>
          最近投影任务 {jobView.job_id.slice(0, 8)} · {jobView.state}
          {jobView.error &&
            ` · ${jobView.error.code}：${jobView.error.message}`}
        </p>
      )}
      <button disabled={locked} onClick={() => void refresh().catch(fail)}>
        刷新标签工作台
      </button>
      <button
        disabled={locked}
        onClick={() => void perform("/api/tags/projections/rebuild", {})}
      >
        重建当前投影
      </button>
      {pending && (
        <div role="alert">
          <p>
            修改结果未确认，请查证或同键重试。
            {pending.kind === "concept" &&
              "刷新后请重填原概念名称与标识，文本未持久化。"}
          </p>
          <button
            disabled={busy}
            onClick={() => {
              setBusy(true);
              working.current = true;
              void resolvePending()
                .then(async (r) => {
                  if (["FOUND", "NONE"].includes(r.state)) {
                    if ("result" in r) trackReceipt(r.result);
                    sessionStorage.removeItem(BOX);
                    setPending(null);
                    setState((old) => (old ? { ...old, current: false } : old));
                    await refresh();
                    if (selected) await inspect(selected);
                    setMessage("已查证修改；已重新读取纠错记录。");
                  } else setMessage("未找到回执，请保留原输入重试。");
                })
                .catch(fail)
                .finally(() => {
                  working.current = false;
                  setBusy(false);
                });
            }}
          >
            查证标签修改
          </button>
          <button
            disabled={busy}
            onClick={() =>
              void perform(
                pending.path,
                pending.body || conceptBody(),
                pending.kind,
              )
            }
          >
            重试原标签修改
          </button>
        </div>
      )}
      <details className="panel">
        <summary>词汇映射与规范概念</summary>
        <label>
          概念名称
          <input
            aria-label="概念名称"
            value={name}
            disabled={busy || (!!pending && pending.kind !== "concept")}
            onChange={(e) => setName(e.target.value)}
          />
        </label>
        <label>
          稳定标识
          <input
            aria-label="概念稳定标识"
            value={slug}
            disabled={busy || (!!pending && pending.kind !== "concept")}
            onChange={(e) => setSlug(e.target.value)}
            placeholder="留空自动生成"
          />
        </label>
        <select
          aria-label="概念类型"
          value={ctype}
          disabled={busy || (!!pending && pending.kind !== "concept")}
          onChange={(e) => setCtype(e.target.value)}
        >
          {["general", "character", "copyright", "artist", "style", "meta"].map(
            (t) => (
              <option key={t}>{t}</option>
            ),
          )}
        </select>
        <button
          disabled={locked || !name.trim()}
          onClick={() =>
            void perform("/api/tags/concepts", conceptBody(), "concept")
          }
        >
          创建规范概念
        </button>
        <label>
          映射模型
          <select
            aria-label="映射模型"
            value={model}
            disabled={locked}
            onChange={(e) => setModel(e.target.value)}
          >
            {models.map((m) => (
              <option key={m.fingerprint} value={m.fingerprint}>
                {m.tagger_id}
              </option>
            ))}
          </select>
        </label>
        <label>
          基础词汇包
          <select
            aria-label="基础词汇包"
            value={vocab}
            disabled={locked}
            onChange={(e) => {
              setVocab(e.target.value);
              setMapping(
                vocabs.find((v) => v.version === e.target.value)?.mappings ||
                  {},
              );
            }}
          >
            {vocabs
              .filter(
                (v) => v.label_manifest_hash === modelInfo?.label_manifest_hash,
              )
              .map((v) => (
                <option key={v.version}>{v.version}</option>
              ))}
          </select>
        </label>
        <label>
          模型原标签
          <select
            aria-label="模型原标签"
            value={labelId}
            disabled={locked}
            onChange={(e) => setLabelId(e.target.value)}
          >
            {labels.map((l) => (
              <option key={l.label_id} value={l.label_id}>
                {l.name}
              </option>
            ))}
          </select>
        </label>
        {labelCursor && (
          <button onClick={() => void loadLabels(labelCursor)}>
            更多模型标签
          </button>
        )}
        <label>
          映射到概念
          <select
            aria-label="映射到概念"
            value={conceptId}
            disabled={locked}
            onChange={(e) => setConceptId(e.target.value)}
          >
            {concepts.map((c) => (
              <option key={c.concept_id} value={c.concept_id}>
                {c.display_name} · {c.slug}
              </option>
            ))}
          </select>
        </label>
        <button
          disabled={locked || !labelId || !conceptId}
          onClick={() =>
            setMapping((old) => ({ ...old, [labelId]: conceptId }))
          }
        >
          加入严格映射草稿
        </button>
        <p>
          映射草稿 {Object.keys(mapping).length} 项；不会把相关词自动当同义词。
        </p>
        <button
          disabled={locked || !modelInfo || !vocabInfo}
          onClick={() =>
            modelInfo &&
            vocabInfo &&
            void perform("/api/tags/vocabularies", {
              format_version: 1,
              version: "v_" + crypto.randomUUID(),
              namespace: vocabInfo.namespace,
              label_manifest_hash: modelInfo.label_manifest_hash,
              mappings: mapping,
            })
          }
        >
          保存新词汇包版本
        </button>
        <button
          disabled={locked || !modelInfo || !vocabInfo}
          onClick={() =>
            modelInfo &&
            void perform("/api/tags/prediction-profiles", {
              tagger_fingerprint: model,
              vocabulary_pack_version: vocab,
              policy: {
                thresholds: modelInfo.default_thresholds,
                enabled_categories: modelInfo.categories.filter(
                  (x) => !["artist", "meta", "provenance"].includes(x),
                ),
                mutual_exclusions: [],
                margin: 0,
              },
            })
          }
        >
          基于词汇包创建预测草案
        </button>
      </details>
      <div className="panel">
        <h3>发布预测草案</h3>
        <select
          aria-label="发布草案"
          value={profile}
          disabled={locked}
          onChange={(e) => {
            setProfile(e.target.value);
            setPreview(null);
          }}
        >
          {profiles.map((p) => (
            <option key={p.profile_id} value={p.profile_id}>
              {p.profile_id.slice(0, 8)} · {p.vocabulary_version}
              {p.active ? " · 当前" : ""}
            </option>
          ))}
        </select>
        <fieldset disabled={locked}>
          <LibraryScope
            libraries={libraries}
            value={scope}
            label="标签工作台图库范围"
            onApply={(ids) => {
              setScope(ids);
              setPreview(null);
              suggestEpoch.current++;
              setSuggestions([]);
              setSuggestCursor(null);
            }}
          />
        </fieldset>
        <button
          disabled={
            locked || !state || !profiles.some((p) => p.profile_id === profile)
          }
          onClick={() => void publishPreview()}
        >
          预览发布范围
        </button>
        {preview && (
          <div>
            <p>
              发布固定范围 {preview.count} 张；发布需校验完整工件，不重新推理。
            </p>
            <label>
              <input
                type="checkbox"
                checked={partial}
                onChange={(e) => setPartial(e.target.checked)}
                disabled={locked}
              />
              允许未完成图片保持未知
            </label>
            <button
              disabled={locked || !state}
              onClick={() =>
                state &&
                void perform(
                  `/api/tags/prediction-profiles/${preview.profile_id}/activate`,
                  {
                    selection_id: preview.selection_id,
                    expected_activation_revision: preview.activation_revision,
                    confirm_partial: partial,
                  },
                )
              }
            >
              确认发布预测草案
            </button>
          </div>
        )}
      </div>
      <div className="panel">
        <h3>新图自动处理</h3>
        <p>
          仅处理启用后新增的资产，不重跑既有图库。关闭自动调度不会取消已排队任务；切换主profile后需重新开启。
        </p>
        <p>
          {autoSettings?.auto_process_new ? "自动调度已开启" : "自动调度关闭"}
        </p>
        <button
          disabled={
            locked ||
            !autoSettings ||
            (!state?.profile_id && !source.state?.active_source_set_id) ||
            (!autoSettings.auto_process_new && !autoSettings.request_available)
          }
          onClick={() => {
            if (autoSettings && state)
              setAutoConfirm({
                expected_revision: autoSettings.revision,
                expected_active_profile_id: state.profile_id,
                expected_active_source_set_id:
                  source.state?.active_source_set_id || null,
                library_scope: {
                  mode: scope.length ? "FIXED_IDS" : "ALL_ENABLED",
                  ids: scope,
                },
                auto_process_new: !autoSettings.auto_process_new,
              });
          }}
        >
          {autoSettings?.auto_process_new
            ? "关闭新图自动处理"
            : "启用新图自动处理"}
        </button>
        {autoConfirm && (
          <div>
            <p>
              确认按当前已选图库范围
              {autoConfirm.auto_process_new ? "开启" : "关闭"}新图自动处理？
            </p>
            <button
              disabled={locked}
              onClick={() =>
                void perform("/api/tags/prediction-settings", autoConfirm)
              }
            >
              确认自动处理设置
            </button>
            <button disabled={locked} onClick={() => setAutoConfirm(null)}>
              取消设置
            </button>
          </div>
        )}
      </div>
      <div className="panel">
        <h3>标签查询</h3>
        <label>
          标签范围
          <select
            aria-label="标签证据范围"
            value={labelScope}
            onChange={(e) => {
              setLabelScope(e.target.value);
              suggestEpoch.current++;
              setSuggestions([]);
              setSuggestCursor(null);
            }}
          >
            <option value="EFFECTIVE">有效标签（含预测）</option>
            <option value="CONFIRMED">仅已确认</option>
            {source.modern && <option value="PREDICTED">仅模型判断</option>}
          </select>
        </label>
        <SourceScope
          value={prediction}
          onChange={(v) => {
            setPrediction(v);
            suggestEpoch.current++;
            setSuggestions([]);
            setSuggestCursor(null);
          }}
          labelScope={labelScope}
          onLabelScope={setLabelScope}
          source={source}
          disabled={locked}
        />
        <button onClick={() => setVisual(!visual)}>
          {visual ? "使用文本条件" : "使用可视化条件"}
        </button>
        {visual ? (
          <TreeEditor node={tree} onChange={setTree} />
        ) : (
          <textarea
            aria-label="标签条件"
            value={text}
            onChange={(e) => setText(e.target.value)}
            placeholder="raw_tag:test_shape AND NOT raw_tag:blue_sky"
          />
        )}
        <p>NOT只排除当前有效标签；未处理图片不视为没有标签。</p>
        <button
          disabled={locked || publicationPending || !state?.current}
          onClick={() => void search()}
        >
          应用条件并查询
        </button>
        <details>
          <summary>浏览全部候选与提示</summary>
          <select
            aria-label="候选字段"
            value={suggestField}
            onChange={(e) => {
              suggestEpoch.current++;
              setSuggestions([]);
              setSuggestCursor(null);
              setSuggestField(e.target.value);
            }}
          >
            {[
              "canonical",
              "raw_tag",
              "character",
              "copyright",
              "artist",
              "user",
            ].map((f) => (
              <option key={f}>{f}</option>
            ))}
          </select>
          <input
            aria-label="候选搜索"
            value={suggestQ}
            onChange={(e) => {
              suggestEpoch.current++;
              setSuggestions([]);
              setSuggestCursor(null);
              setSuggestQ(e.target.value);
            }}
          />
          <select
            aria-label="候选范围"
            value={suggestScope}
            onChange={(e) => {
              suggestEpoch.current++;
              setSuggestions([]);
              setSuggestCursor(null);
              setSuggestScope(e.target.value);
            }}
          >
            <option value="current_library">当前图库候选</option>
            <option value="all_known">全部已知候选</option>
          </select>
          <button onClick={() => void suggest()}>读取候选</button>
          {suggestions.map((s) => (
            <button
              key={s.candidate_id}
              onClick={() => {
                setVisual(false);
                setText((old) =>
                  old
                    ? `(${old}) AND ${s.field}:${JSON.stringify(s.canonical_value)}`
                    : `${s.field}:${JSON.stringify(s.canonical_value)}`,
                );
              }}
            >
              {s.display_label} · {s.match_count ?? "未计数"}
            </button>
          ))}
          {suggestCursor && (
            <button onClick={() => void suggest(suggestCursor)}>
              更多候选
            </button>
          )}
        </details>
      </div>
      {result && (
        <div>
          <p>
            {result.label_scope === "EFFECTIVE" ? "有效标签" : "仅已确认"} ·
            匹配 {result.count} 张 · 未知 {result.unknown_count} 张 ·{" "}
            {result.canonical_text}
          </p>
          <div className="gallery">
            {result.results.map((a) => (
              <button
                className="asset"
                key={a.asset_id}
                disabled={locked}
                onClick={() => void inspect(a)}
              >
                <div className="thumb">
                  <PrivateImage assetId={a.asset_id} alt={a.display_name} />
                </div>
                <span>{a.display_name}</span>
              </button>
            ))}
          </div>
          {result.next_cursor && (
            <button
              disabled={locked}
              onClick={() => void search(result.next_cursor)}
            >
              更多标签结果
            </button>
          )}
        </div>
      )}
      {selected && (
        <div className="panel" aria-label="标签纠错">
          <h3>{selected.display_name} · 按需纠错</h3>
          <div className="annotation-mini">
            <PrivateImage
              assetId={selected.asset_id}
              alt={selected.display_name}
            />
          </div>
          <label>
            对比模型草案（不发布）
            <select
              aria-label="对比模型草案（不发布）"
              value={inspectionProfile}
              disabled={locked}
              onChange={(e) => {
                const value = e.target.value;
                inspectionProfileRef.current = value;
                setInspectionProfile(value);
                void inspect(selected, value || state?.profile_id);
              }}
            >
              <option value="">当前生效标签</option>
              {profiles.map((p) => (
                <option key={p.profile_id} value={p.profile_id}>
                  {models.find((m) => m.fingerprint === p.fingerprint)
                    ?.tagger_id || p.fingerprint.slice(0, 8)}{" "}
                  · {p.profile_id.slice(0, 8)}
                </option>
              ))}
            </select>
          </label>
          {rawDetail && (
            <p>
              草案完整原始分数按词表分页，未按阈值筛选。纠错单独保存，可撤销；不会改变模型分数或激活草案。原始标签抑制只作用于当前模型的词汇命名空间。
            </p>
          )}
          <button disabled={locked} onClick={() => void inspect(selected)}>
            刷新纠错记录
          </button>
          <button
            disabled={locked}
            onClick={() => {
              detailEpoch.current++;
              setSelected(null);
            }}
          >
            关闭纠错
          </button>
          <label>
            添加已确认概念
            <select
              aria-label="添加已确认概念"
              value={conceptId}
              onChange={(e) => setConceptId(e.target.value)}
            >
              {concepts.map((c) => (
                <option key={c.concept_id} value={c.concept_id}>
                  {c.display_name}
                </option>
              ))}
            </select>
          </label>
          <button
            disabled={locked || !detailReady || !conceptId}
            onClick={() => correct({ concept_id: conceptId }, "ADD_CONFIRMED")}
          >
            添加已确认标签
          </button>
          {remapWarnings.map((tag) => (
            <p role="status" key={tag}>
              标签 {tag}{" "}
              已映射到规范概念，旧抑制仅保留原始目标。请按需复核新概念。
            </p>
          ))}
          {output.map((label) => {
            const activeProfile = profiles.find(
                (p) => p.profile_id === resolvedProfile,
              ),
              pack = vocabs.find(
                (v) => v.version === activeProfile?.vocabulary_version,
              );
            const cid = pack?.mappings[label.label_id];
            const target: Target = cid
              ? { concept_id: cid }
              : {
                  namespace: (pack?.namespace || "").normalize("NFC"),
                  raw_category: label.category,
                  raw_tag: label.name.normalize("NFC"),
                };
            return (
              <div key={label.label_id}>
                <span>
                  {label.name} · 模型预测 {label.score.toFixed(3)}
                </span>
                <button
                  disabled={locked || !detailReady || !pack}
                  onClick={() => correct(target, "SUPPRESS_PREDICTION")}
                >
                  这个标签不对：{label.name}
                </button>
              </div>
            );
          })}
          {predictionCursor && (
            <button
              disabled={locked || detailPaging || !detailReady}
              onClick={() => {
                if (detailPaging) return;
                setDetailPaging(true);
                const ticket = detailEpoch.current;
                const path = rawDetail
                  ? `/api/assets/${selected.asset_id}/tags?profile_id=${encodeURIComponent(resolvedProfile || "")}&cursor=${encodeURIComponent(predictionCursor)}`
                  : `/api/assets/${selected.asset_id}/tags?partition=predicted&partition_cursor=${encodeURIComponent(predictionCursor)}`;
                void request<{
                  predicted?: typeof output;
                  items?: {
                    raw_tag: string;
                    category: string;
                    label_id: string;
                    score: number;
                  }[];
                  next_cursor: string | null;
                }>(path)
                  .then((r) => {
                    if (alive.current && ticket === detailEpoch.current) {
                      const next = rawDetail
                        ? r.predicted || []
                        : (r.items || []).map((t) => ({
                            ...t,
                            name: t.raw_tag,
                          }));
                      setOutput((old) => [...old, ...next]);
                      setPredictionCursor(r.next_cursor);
                    }
                  })
                  .catch((e) => {
                    if (ticket === detailEpoch.current) fail(e);
                  })
                  .finally(() => {
                    if (ticket === detailEpoch.current) setDetailPaging(false);
                  });
              }}
            >
              更多预测标签
            </button>
          )}
          {history.map((e) => (
            <div key={e.event_id}>
              <span>
                {e.action} · revision {e.revision}
              </span>
              {retractable.has(e.event_id) && (
                <button
                  disabled={locked || !detailReady}
                  onClick={() => correct(e.target_key, "RETRACT", e.event_id)}
                >
                  撤销纠错 {e.event_id.slice(0, 8)}
                </button>
              )}
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
