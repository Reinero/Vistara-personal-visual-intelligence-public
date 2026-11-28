import { useEffect, useState } from "react";
import { APIError, request } from "../../shared/api";
import type { TagCondition } from "./tagPreviewQuery";

type Row = {
  raw_tag: string;
  category: string;
  name: string;
  aliases: string[];
  field: "canonical" | "raw_tag";
  value: string;
  source_ids: string[];
  count: number;
  unknown: number;
  match_kind: "exact" | "prefix" | "other" | null;
};
type Page = {
  items: Row[];
  next_cursor: string | null;
  projection_version: string;
  alias_revision: number;
  common_unknown: number | null;
  coverage?: Record<string, "READY" | "UNKNOWN"> | null;
};
const types: Record<string, string> = {
  general: "普通",
  character: "角色",
  copyright: "作品",
  artist: "画师",
  meta: "元数据",
  rating: "分级",
};

const matchLabels = {
  exact: "原词或登记名称精确命中",
  prefix: "前缀匹配",
  other: "其他文字匹配",
};

export function shortModelName(name: string) {
  switch (name) {
    case "SmilingWolf-wd-swinv2-tagger-v3":
      return "WD";
    case "pixai-tagger-v1.0":
      return "PixAI";
    default:
      return name;
  }
}

export function TagPreviewSidebar({
  projection,
  source,
  asset,
  scopeText,
  name,
  sourceIds,
  disabled = false,
  onAdd,
  onSearch,
}: {
  projection: string;
  source: string;
  asset?: string;
  scopeText: string;
  name: (id: string) => string;
  sourceIds: string[];
  disabled?: boolean;
  onAdd: (term: TagCondition) => void;
  onSearch: (term: TagCondition) => void;
}) {
  const [word, setWord] = useState("");
  const [q, setQ] = useState("");
  const [cursor, setCursor] = useState<string>();
  const [expanded, setExpanded] = useState(
    () => window.matchMedia("(min-width: 901px)").matches,
  );
  const key = JSON.stringify([projection, source, asset, q, cursor]);
  const [answer, setAnswer] = useState<{
    key: string;
    page?: Page;
    error?: string;
  }>();
  const result = answer?.key === key ? answer : undefined;
  const page = result?.page;
  useEffect(() => {
    const abort = new AbortController();
    const params = new URLSearchParams({
      projection_id: projection,
      source,
      q,
    });
    if (asset) params.set("asset_id", asset);
    if (cursor) params.set("cursor", cursor);
    void request<Page>(`/api/browse/tag-index?${params}`, {
      signal: abort.signal,
    })
      .then((page) => {
        if (abort.signal.aborted) return;
        if (page.projection_version !== projection)
          throw new APIError("QUERY_CONTEXT_CHANGED", "发布结果已变化");
        setAnswer({ key, page });
      })
      .catch((e: unknown) => {
        if (!abort.signal.aborted)
          setAnswer({
            key,
            error: e instanceof Error ? e.message : "标签计数不可用",
          });
      });
    return () => abort.abort();
  }, [projection, source, asset, q, cursor, key]);

  const term = (row: Row, group: TagCondition["group"]): TagCondition => ({
    field: row.field,
    value: row.value,
    label: row.name || row.raw_tag,
    group,
  });
  return (
    <details
      className="tag-sidebar"
      open={expanded}
      onToggle={(event) => setExpanded(event.currentTarget.open)}
    >
      <summary>{asset ? "当前图片的标签" : "浏览图库标签"}</summary>
      <small>全库 · 当前来源范围：{scopeText}</small>
      {page && page.common_unknown !== null && page.common_unknown > 0 && (
        <small>{page.common_unknown} 张覆盖未知，未计入标签命中</small>
      )}
      {asset && page?.coverage && (
        <small>
          当前图片：
          {Object.entries(page.coverage)
            .map(
              ([id, coverage]) =>
                `${shortModelName(name(id))} ${coverage === "READY" ? "已覆盖" : "覆盖未知"}`,
            )
            .join(" · ")}
        </small>
      )}
      {sourceIds.length > 0 && (
        <details className="tag-sidebar-models">
          <summary>完整模型名</summary>
          {sourceIds.map((id) => {
            const model = name(id);
            const short = shortModelName(model);
            return (
              <small key={id}>
                {short === model ? model : `${short} · ${model}`}
              </small>
            );
          })}
        </details>
      )}
      <small>点标签独立搜索，＋ 加入，− 排除</small>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          setCursor(undefined);
          setQ(word.trim());
        }}
      >
        <input
          aria-label="查找侧栏标签"
          value={word}
          maxLength={128}
          onChange={(e) => setWord(e.target.value)}
          onKeyDown={(event) => {
            if (
              event.key === "Enter" &&
              (event.nativeEvent.isComposing || event.keyCode === 229)
            )
              event.preventDefault();
          }}
        />
        <button>查找标签</button>
      </form>
      {q && (
        <button
          type="button"
          onClick={() => {
            setQ("");
            setWord("");
            setCursor(undefined);
          }}
        >
          清除查找
        </button>
      )}
      {!result && <p role="status">正在读取标签及计数…</p>}
      {result?.error && <p role="alert">计数不可用：{result.error}</p>}
      {result?.page?.items.length === 0 && (
        <p>{q ? "未找到匹配的标签。" : "暂无已发布模型标签。"}</p>
      )}
      {page?.items.map((row, index) => {
        const names = [row.name, ...row.aliases].filter(Boolean);
        return (
          <div key={JSON.stringify([row.raw_tag, row.category, row.value])}>
            {row.match_kind &&
              row.match_kind !== page.items[index - 1]?.match_kind && (
                <h3 className="tag-sidebar-match">
                  {matchLabels[row.match_kind]}
                </h3>
              )}
            <article data-category={row.category}>
              <div className="tag-sidebar-line">
                <button
                  type="button"
                  className="tag-sidebar-term"
                  aria-label={`独立搜索 ${row.raw_tag}`}
                  title={`独立搜索 ${row.raw_tag}`}
                  disabled={disabled}
                  onClick={() => onSearch(term(row, "include"))}
                >
                  <strong>{row.raw_tag}</strong>
                </button>
                <button
                  type="button"
                  className="tag-sidebar-add"
                  aria-label={`加入当前筛选 ${row.raw_tag}`}
                  title={`加入当前筛选 ${row.raw_tag}`}
                  disabled={disabled}
                  onClick={() => onAdd(term(row, "refine"))}
                >
                  ＋
                </button>
                <button
                  type="button"
                  className="tag-sidebar-add"
                  aria-label={`排除标签 ${row.raw_tag}`}
                  title={`从当前结果排除 ${row.raw_tag}`}
                  disabled={disabled}
                  onClick={() => onAdd(term(row, "exclude"))}
                >
                  −
                </button>
                <span
                  className="tag-sidebar-count"
                  aria-label={`全库命中 ${row.count} 张`}
                >
                  {row.count}
                </span>
              </div>
              {names.length > 0 && (
                <small className="tag-sidebar-names">{names.join(" · ")}</small>
              )}
              <div className="tag-sidebar-meta">
                <span className="tag-sidebar-type">
                  {types[row.category] ?? "未分类"}
                </span>
                <small>
                  {row.source_ids
                    .map((id) => shortModelName(name(id)))
                    .join(" · ")}
                </small>
                {page.common_unknown === null && (
                  <small>{row.unknown} 张覆盖未知</small>
                )}
              </div>
            </article>
          </div>
        );
      })}
      {(cursor || result?.page?.next_cursor) && (
        <div>
          <button
            disabled={!cursor}
            onClick={() => {
              setCursor(undefined);
            }}
          >
            首页
          </button>
          <button
            disabled={!result?.page?.next_cursor}
            onClick={() => {
              setCursor(result?.page?.next_cursor ?? undefined);
            }}
          >
            下一页标签
          </button>
        </div>
      )}
    </details>
  );
}
