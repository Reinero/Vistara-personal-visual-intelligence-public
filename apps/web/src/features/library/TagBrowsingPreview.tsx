import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowLeft, ArrowRight, Search, X } from "lucide-react";
import {
  APIError,
  request,
  sessionFromURL,
  setToken,
  type Asset,
  type Detail,
} from "../../shared/api";
import { PrivateImage } from "../../shared/PrivateImage";
import { ImageViewer } from "./ImageViewer";
import { shortModelName, TagPreviewSidebar } from "./TagPreviewSidebar";
import {
  useBrowseNavigation,
  navigationKey,
  type NavigationOrigin,
} from "./useBrowseNavigation";
import {
  conditionKey,
  parseTagInput,
  tagExpression,
  type TagCondition,
} from "./tagPreviewQuery";
import "./TagBrowsingPreview.css";

type Context = {
  projection_id: string;
  source_set_id: string;
  members: { source_id: string; fingerprint: string }[];
};
type Concept = { slug: string; display_name: string; type: string };
type Item = Asset & {
  matched_evidence?: { source_id?: string; raw_tag?: string }[];
};
type QueryPage = {
  items: Item[];
  total_count: number;
  query_unknown_count?: number;
  next_cursor: string | null;
  projection_version?: string;
  source_set_id?: string;
  tag_aliases_revision?: number;
};
const json = { "Content-Type": "application/json" };
const labelError = (error: unknown) =>
  error instanceof APIError &&
  ["QUERY_CONTEXT_CHANGED", "CURSOR_STALE", "NAVIGATION_STALE"].includes(
    error.code,
  )
    ? "发布结果已变化，请刷新后再浏览。"
    : error instanceof Error
      ? error.message
      : "读取失败，请重试。";

export function TagBrowsingPreview() {
  const [token] = useState(sessionFromURL);
  if (!token)
    return (
      <main className="tag-preview-connect">
        <h1>标签浏览预览</h1>
        <p>请从本机启动命令打开已连接的预览页。</p>
        <a href="/">返回默认图库</a>
      </main>
    );
  return <ConnectedPreview token={token} />;
}

function ConnectedPreview({ token }: { token: string }) {
  const [connected, setConnected] = useState(false);
  useEffect(() => {
    setToken(token);
    setConnected(true);
  }, [token]);
  return connected ? <PreviewLibrary /> : null;
}

function PreviewLibrary() {
  const [context, setContext] = useState<Context>();
  const [names, setNames] = useState<Record<string, string>>({});
  const [contextError, setContextError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [terms, setTerms] = useState<TagCondition[]>([]);
  const [mode, setMode] = useState<"AND" | "OR">("AND");
  const [source, setSource] = useState("any");
  const [word, setWord] = useState("");
  const [choices, setChoices] = useState<{
    items: Concept[];
    group: TagCondition["group"];
  }>();
  const [wordError, setWordError] = useState("");
  const [resolving, setResolving] = useState(false);
  const lookup = useRef<AbortController | undefined>(undefined);
  const [fetching, setFetching] = useState(false);
  const [error, setError] = useState("");
  const [page, setPage] = useState<QueryPage & { key: string }>();
  const [entry, setEntry] = useState<Detail>();
  const [opening, setOpening] = useState(false);
  const [last, setLast] = useState<string>();
  const scroll = useRef(0);
  const restore = useRef(false);
  const fetchController = useRef<AbortController | undefined>(undefined);
  const openController = useRef<AbortController | undefined>(undefined);
  const cards = useRef(new Map<string, HTMLButtonElement>());
  const expr = tagExpression(terms, mode);
  const params = useMemo(
    () => ({
      filters: { sort: "imported_desc" },
      filter_query: expr,
      query_schema_version: 3,
      label_scope: source === "all" ? "PREDICTED" : "EFFECTIVE",
      prediction_scope: {
        selection:
          source === "any" || source === "all" ? "ALL_ACTIVE" : "FIXED_SOURCES",
        source_ids: source === "any" || source === "all" ? [] : [source],
        support: source === "all" ? "ALL" : "ANY",
      },
    }),
    [expr, source],
  );
  const key = JSON.stringify([params, context, refresh]);
  const visible = page?.key === key ? page : undefined;
  const name = (id: string) => names[id] || id;
  const scopeText =
    source === "any"
      ? "任一活动来源"
      : source === "all"
        ? "两模型均支持"
        : `仅 ${shortModelName(name(source))}`;

  useEffect(() => {
    const abort = new AbortController();
    setContextError("");
    void Promise.all([
      request<{
        projection_id: string;
        valid: boolean;
        active_source_set_id: string;
        members: { source_id: string; profile_id: string }[];
      }>("/api/tags/source-set-state", { signal: abort.signal }),
      request<{ items: { source_id: string; display_name: string }[] }>(
        "/api/tags/model-sources?limit=200",
        { signal: abort.signal },
      ),
    ])
      .then(async ([active, registry]) => {
        if (
          !active.valid ||
          !active.active_source_set_id ||
          !active.members.length
        )
          throw new Error("这一图库暂无可用的共同发布标签。");
        const members = await Promise.all(
          active.members.map(async (member) => {
            const profile = await request<{ fingerprint: string }>(
              `/api/tags/prediction-profiles/${encodeURIComponent(member.profile_id)}`,
              { signal: abort.signal },
            );
            return {
              source_id: member.source_id,
              fingerprint: profile.fingerprint,
            };
          }),
        );
        if (abort.signal.aborted) return;
        setNames(
          Object.fromEntries(
            registry.items.map((item) => [item.source_id, item.display_name]),
          ),
        );
        setContext({
          members,
          source_set_id: active.active_source_set_id,
          projection_id: active.projection_id,
        });
      })
      .catch((e: unknown) => {
        if (!abort.signal.aborted) setContextError(labelError(e));
      });
    return () => abort.abort();
  }, [refresh]);

  async function load(cursor?: string) {
    if (!context) return;
    fetchController.current?.abort();
    const abort = new AbortController();
    fetchController.current = abort;
    setFetching(true);
    setError("");
    try {
      const next = await request<QueryPage>("/api/browse/query", {
        method: "POST",
        headers: json,
        signal: abort.signal,
        body: JSON.stringify({ ...params, cursor, limit: 50 }),
      });
      if (abort.signal.aborted) return;
      if (
        expr &&
        (next.projection_version !== context.projection_id ||
          next.source_set_id !== context.source_set_id)
      )
        throw new APIError("QUERY_CONTEXT_CHANGED", "发布结果已变化。");
      setPage((old) => ({
        ...next,
        key,
        items:
          cursor && old?.key === key
            ? [
                ...new Map(
                  [...old.items, ...next.items].map((item) => [
                    item.asset_id,
                    item,
                  ]),
                ).values(),
              ]
            : next.items,
      }));
    } catch (e) {
      if (!abort.signal.aborted) {
        setError(labelError(e));
        setPage(undefined);
      }
    } finally {
      if (!abort.signal.aborted) setFetching(false);
    }
  }

  useEffect(() => {
    openController.current?.abort();
    setOpening(false);
    if (context) void load();
    return () => fetchController.current?.abort();
  }, [key]);
  useEffect(
    () => () => {
      lookup.current?.abort();
      openController.current?.abort();
    },
    [],
  );

  function apply(term: TagCondition, replace = false) {
    if (
      !replace &&
      terms.length >= 12 &&
      !terms.some((old) => conditionKey(old) === conditionKey(term))
    ) {
      setWordError("最多保留 12 项筛选，请先移除一项。");
      return;
    }
    setTerms((old) =>
      replace
        ? [term]
        : old.some((item) => conditionKey(item) === conditionKey(term))
          ? old
          : [...old, term],
    );
    if (replace) {
      setMode("AND");
    }
    setEntry(undefined);
    setLast(undefined);
    restore.current = false;
    window.scrollTo(0, 0);
  }

  async function resolve(group: TagCondition["group"]) {
    if (!context || !word.trim()) return;
    let value: string;
    try {
      ({ value, group } = parseTagInput(word, group));
    } catch (e) {
      setWordError(labelError(e));
      return;
    }
    lookup.current?.abort();
    const abort = new AbortController();
    lookup.current = abort;
    setResolving(true);
    setChoices(undefined);
    setWordError("");
    try {
      if (!/\p{Script=Han}/u.test(value)) {
        const catalogues = await Promise.all(
          context.members.map(({ fingerprint }) =>
            request<{ items: unknown[] }>(
              `/api/tags/predictors/${encodeURIComponent(fingerprint)}/catalogue?exact=true&q=${encodeURIComponent(value)}`,
              { signal: abort.signal },
            ),
          ),
        );
        if (abort.signal.aborted) return;
        if (catalogues.some(({ items }) => items.length)) {
          apply({ field: "raw_tag", value, label: value, group });
          setWord("");
          return;
        }
      }
      const found = await request<{ matches: { concept: Concept }[] }>(
        `/api/tags/resolve-name?alias=${encodeURIComponent(value)}`,
        { signal: abort.signal },
      );
      if (abort.signal.aborted) return;
      const items = [
        ...new Map(
          found.matches.map(({ concept }) => [concept.slug, concept]),
        ).values(),
      ];
      if (items.length === 1) {
        apply({ field: "tag", value, label: value, group });
        setWord("");
      } else if (items.length) setChoices({ items, group });
      else setWordError(`没有登记「${value}」。请修改词或输入英文原词。`);
    } catch (e) {
      if (!abort.signal.aborted) setWordError(labelError(e));
    } finally {
      if (!abort.signal.aborted) setResolving(false);
    }
  }

  async function open(asset: Item) {
    if (opening || !visible) return;
    const abort = new AbortController();
    openController.current = abort;
    setOpening(true);
    setError("");
    try {
      const detail = await request<Detail>(`/api/assets/${asset.asset_id}`, {
        signal: abort.signal,
      });
      if (
        !abort.signal.aborted &&
        !detail.hidden &&
        detail.asset_id === asset.asset_id
      ) {
        scroll.current = window.scrollY;
        setLast(detail.asset_id);
        setEntry(detail);
        window.scrollTo(0, 0);
      }
    } catch (e) {
      if (!abort.signal.aborted) setError(labelError(e));
    } finally {
      if (!abort.signal.aborted) setOpening(false);
    }
  }

  function back(assetId: string) {
    setLast(assetId);
    restore.current = true;
    setEntry(undefined);
  }

  useEffect(() => {
    if (entry || !restore.current || fetching) return;
    if (last && !cards.current.has(last) && visible?.next_cursor && !error) {
      void load(visible.next_cursor);
      return;
    }
    restore.current = false;
    window.scrollTo(0, scroll.current);
    const card = last ? cards.current.get(last) : undefined;
    if (
      card &&
      (card.getBoundingClientRect().bottom < 0 ||
        card.getBoundingClientRect().top > window.innerHeight)
    )
      card.scrollIntoView({ block: "center" });
    card?.focus({ preventScroll: true });
  }, [entry, fetching, visible, last, error]);

  const origin = useMemo<NavigationOrigin>(
    () =>
      expr && context
        ? {
            kind: "QUERY",
            ...params,
            expected_projection_id: context.projection_id,
            expected_source_set_id: context.source_set_id,
            expected_tag_aliases_revision: visible?.tag_aliases_revision,
          }
        : { kind: "CATALOG", filters: params.filters },
    [expr, context, params, visible?.tag_aliases_revision],
  );

  return (
    <main className="tag-pilot">
      <header className="tag-pilot-header">
        <div>
          <span>PVI / 本机预览</span>
          <h1>标签图库</h1>
        </div>
        <a href="/">默认图库</a>
      </header>
      <section className="tag-pilot-filter" aria-label="当前筛选">
        <div className="tag-pilot-current">
          <strong>当前筛选</strong>
          <span>{scopeText}</span>
          {!terms.length && <span>全部图片</span>}
          {terms.map((term) => (
            <span
              className={term.group === "exclude" ? "tag-pilot-negative" : ""}
              key={conditionKey(term)}
            >
              {term.group === "exclude"
                ? "排除 "
                : term.group === "refine"
                  ? "并且 "
                  : ""}
              {term.label}
              {!entry && (
                <button
                  type="button"
                  aria-label={`移除 ${term.label}`}
                  onClick={() => {
                    setTerms(terms.filter((x) => x !== term));
                    setLast(undefined);
                  }}
                >
                  <X size={14} />
                </button>
              )}
            </span>
          ))}
          {!entry && terms.some((term) => term.group === "exclude") && (
            <button
              type="button"
              onClick={() => {
                setTerms((old) => {
                  const lastExcluded = [...old]
                    .reverse()
                    .find((term) => term.group === "exclude");
                  return old.filter((term) => term !== lastExcluded);
                });
              }}
            >
              撤销排除
            </button>
          )}
          {terms.filter((term) => term.group === "include").length > 1 && (
            <span>{mode === "AND" ? "全部满足" : "任一满足"}</span>
          )}
        </div>
        {!entry && (
          <>
            <form
              className="tag-pilot-search"
              onSubmit={(event) => {
                event.preventDefault();
                void resolve("include");
              }}
            >
              <label className="tag-pilot-input">
                <Search size={19} />
                <input
                  aria-label="输入标签"
                  placeholder="标签或命令，如 $tag:long_hair、$-tag:long_hair"
                  value={word}
                  onChange={(event) => {
                    lookup.current?.abort();
                    setResolving(false);
                    setWord(event.target.value);
                    setChoices(undefined);
                    setWordError("");
                  }}
                  onKeyDown={(event) => {
                    if (
                      event.key === "Enter" &&
                      (event.nativeEvent.isComposing || event.keyCode === 229)
                    )
                      event.preventDefault();
                  }}
                />
              </label>
              <button
                className="tag-pilot-primary"
                disabled={!context || !word.trim() || resolving || opening}
              >
                {word.trimStart().startsWith("$") ? "执行命令" : "加入筛选"}
              </button>
              <button
                type="button"
                disabled={!context || !word.trim() || resolving || opening || word.trimStart().startsWith("$")}
                onClick={() => void resolve("exclude")}
              >
                排除标签
              </button>
            </form>
            <div className="tag-pilot-options">
              <label>
                匹配方式{" "}
                <select
                  value={mode}
                  disabled={opening}
                  onChange={(event) =>
                    setMode(event.target.value as "AND" | "OR")
                  }
                >
                  <option value="AND">全部满足</option>
                  <option value="OR">任一满足</option>
                </select>
              </label>
              <label>
                模型范围{" "}
                <select
                  value={source}
                  disabled={opening}
                  onChange={(event) => setSource(event.target.value)}
                >
                  <option value="any">任一活动来源</option>
                  {context?.members.map(({ source_id }) => (
                    <option key={source_id} value={source_id}>
                      仅 {shortModelName(name(source_id))}
                    </option>
                  ))}
                  {context?.members.length === 2 && (
                    <option value="all">两模型均支持</option>
                  )}
                </select>
              </label>
            </div>
            {wordError && <p role="alert">{wordError}</p>}
            {choices && (
              <div
                className="tag-pilot-options"
                role="group"
                aria-label="选择标签含义"
              >
                <span>请选择「{word}」的含义</span>
                {choices.items.map((concept) => (
                  <button
                    key={concept.slug}
                    onClick={() => {
                      apply({
                        field: "canonical",
                        value: concept.slug,
                        label: concept.display_name,
                        group: choices.group,
                      });
                      setWord("");
                      setChoices(undefined);
                    }}
                  >
                    {concept.display_name} · {concept.type} · {concept.slug}
                  </button>
                ))}
              </div>
            )}
          </>
        )}
      </section>
      <div className="tag-pilot-layout" hidden={!!entry}>
        {context && (
          <TagPreviewSidebar
            key={`${context.projection_id}:${source}`}
            projection={context.projection_id}
            source={source}
            scopeText={scopeText}
            name={name}
            sourceIds={context.members.map(({ source_id }) => source_id)}
            onAdd={apply}
            onSearch={(term) => apply(term, true)}
          />
        )}
        <section aria-label="图库结果">
          <div className="tag-pilot-count" aria-live="polite">
            {visible
              ? `${visible.total_count} 张匹配 · ${visible.items.length} 张已加载`
              : error || contextError
                ? ""
                : "正在读取图库…"}
            {visible?.query_unknown_count
              ? ` · ${visible.query_unknown_count} 张判断未知，未计入匹配`
              : ""}
            {terms.some((term) => term.group === "exclude") && (
              <small>
                「模型未检出」依据所选来源的发布标签。画面尚未目视确认。
              </small>
            )}
          </div>
          {(error || contextError) && (
            <p role="alert">
              {error || contextError}{" "}
              <button
                onClick={() => {
                  setContext(undefined);
                  setError("");
                  setRefresh(refresh + 1);
                }}
              >
                刷新结果
              </button>
            </p>
          )}
          {visible?.items.length === 0 && (
            <p>没有符合当前条件的图片。可移除一项条件或切换模型范围。</p>
          )}
          <div className="tag-pilot-grid">
            {visible?.items.map((item) => (
              <button
                className="tag-pilot-card"
                key={item.asset_id}
                data-asset-id={item.asset_id}
                data-current={last === item.asset_id || undefined}
                ref={(button) => {
                  if (button) cards.current.set(item.asset_id, button);
                  else cards.current.delete(item.asset_id);
                }}
                onClick={() => void open(item)}
                aria-label={`查看 ${item.display_name}`}
              >
                <PrivateImage assetId={item.asset_id} alt={item.display_name} />
                <span title={item.display_name}>{item.display_name}</span>
              </button>
            ))}
          </div>
          {visible?.next_cursor && (
            <button
              className="tag-pilot-more"
              disabled={fetching || opening}
              onClick={() => void load(visible.next_cursor!)}
            >
              加载更多
            </button>
          )}
        </section>
      </div>
      {entry && context && (
        <PreviewDetail
          initial={entry}
          origin={origin}
          context={context}
          source={source}
          scopeText={scopeText}
          name={name}
          onBack={back}
          onTag={apply}
        />
      )}
    </main>
  );
}

function PreviewDetail({
  initial,
  origin,
  context,
  source,
  scopeText,
  name,
  onBack,
  onTag,
}: {
  initial: Detail;
  origin: NavigationOrigin;
  context: Context;
  source: string;
  scopeText: string;
  name: (id: string) => string;
  onBack: (id: string) => void;
  onTag: (tag: TagCondition, replace: boolean) => void;
}) {
  const [error, setError] = useState("");
  const nav = useBrowseNavigation(initial, origin, true, (e) =>
    setError(labelError(e)),
  );
  const detail = nav.value?.detail || initial;
  const valid = nav.value && nav.state !== "STALE";
  const busy = nav.state === "OPENING" || nav.state === "NAVIGATING";
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    panel.current?.focus();
  }, []);
  return (
    <section
      ref={panel}
      aria-label="图片详情"
      className="tag-pilot-detail"
      tabIndex={-1}
      onKeyDown={(event) => {
        const target = event.target as HTMLElement;
        const step = navigationKey(
          event.nativeEvent,
          /^(INPUT|SELECT|TEXTAREA)$/.test(target.tagName) ||
            target.isContentEditable,
          true,
        );
        if (event.key === "Escape" && !document.fullscreenElement)
          onBack(detail.asset_id);
        if (step && !busy && valid) {
          event.preventDefault();
          void nav.move(step);
        }
      }}
    >
      <div className="tag-pilot-detailbar">
        <button onClick={() => onBack(detail.asset_id)}>返回列表</button>
        <button
          disabled={!valid || busy || !!nav.value?.result.at_first}
          onClick={() => void nav.move("PREVIOUS")}
        >
          <ArrowLeft size={16} /> 上一张
        </button>
        <button
          disabled={!valid || busy || !!nav.value?.result.at_last}
          onClick={() => void nav.move("NEXT")}
        >
          下一张 <ArrowRight size={16} />
        </button>
        <strong
          data-current-asset-id={detail.asset_id}
          title={detail.display_name}
        >
          {detail.display_name}
        </strong>
      </div>
      {(error || nav.message) && <p role="alert">{error || nav.message}</p>}
      <div className="tag-pilot-detail-grid">
        <TagPreviewSidebar
          key={detail.asset_id}
          asset={detail.asset_id}
          projection={context.projection_id}
          source={source}
          scopeText={scopeText}
          name={name}
          sourceIds={context.members.map(({ source_id }) => source_id)}
          disabled={nav.state === "STALE"}
          onAdd={(term) => onTag(term, false)}
          onSearch={(term) => onTag(term, true)}
        />
        <div className="tag-pilot-viewer">
          {valid ? (
            <ImageViewer
              assetId={detail.asset_id}
              width={detail.width}
              height={detail.height}
              alt={detail.display_name}
              media={nav.value?.result.current}
              onMediaError={nav.invalidate}
            />
          ) : (
            <p role="status">
              {busy ? "正在读取图片…" : "请返回列表核对结果。"}
            </p>
          )}
        </div>
      </div>
    </section>
  );
}
