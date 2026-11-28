import { useEffect, useState } from "react";
import { APIError, request } from "../../shared/api";
import type { TagCondition } from "./tagPreviewQuery";
import "./PublishedTagComparison.css";

type Published = {
  asset_id: string;
  projection_version: string;
  source_set_id: string;
  sources: {
    source_id: string;
    coverage: string;
    tags: {
      raw_tag: string;
      concept: { slug: string; display_name: string } | null;
      category: string;
    }[];
  }[];
};

export function PublishedTagComparison({
  assetId,
  projectionId,
  sourceSetId,
  name,
  disabled,
  onAdd,
  onSearch,
}: {
  assetId: string;
  projectionId?: string | null;
  sourceSetId?: string | null;
  name: (id: string) => string;
  disabled?: boolean;
  onAdd: (tag: TagCondition) => void;
  onSearch: (tag: TagCondition) => void;
}) {
  const key = JSON.stringify([assetId, projectionId, sourceSetId]);
  const [read, setRead] = useState<{
    key: string;
    data?: Published;
    error?: string;
  }>();
  useEffect(() => {
    if (!projectionId || !sourceSetId) return;
    const abort = new AbortController();
    const query = new URLSearchParams({ projection_id: projectionId });
    void request<Published>(
      `/api/browse/assets/${encodeURIComponent(assetId)}/published-tags?${query}`,
      {
        signal: abort.signal,
      },
    )
      .then((data) => {
        if (abort.signal.aborted) return;
        if (
          data.asset_id !== assetId ||
          data.projection_version !== projectionId ||
          data.source_set_id !== sourceSetId
        ) {
          throw new APIError(
            "QUERY_CONTEXT_CHANGED",
            "发布结果已变化，请返回列表刷新。",
          );
        }
        setRead({ key, data });
      })
      .catch((error: unknown) => {
        if (!abort.signal.aborted)
          setRead({
            key,
            error:
              error instanceof APIError &&
              error.code === "QUERY_CONTEXT_CHANGED"
                ? "发布结果已变化，请返回列表刷新。"
                : "无法读取这张图片的发布标签。",
          });
      });
    return () => abort.abort();
  }, [assetId, projectionId, sourceSetId, key]);
  const result = read?.key === key ? read : undefined;

  return (
    <aside className="pvi-tag-comparison" aria-label="图片标签对比">
      <h2>图片标签</h2>
      <p>按活动模型来源并列显示。点击标签加入当前筛选。</p>
      {!projectionId || !sourceSetId ? (
        <p role="status">当前图库暂无可用的模型发布标签。</p>
      ) : result?.error ? (
        <p role="alert">{result.error}</p>
      ) : !result?.data ? (
        <p role="status">正在读取发布标签…</p>
      ) : (
        <div className="pvi-tag-comparison-columns">
          {result.data.sources.map((source) => (
            <section
              className="pvi-tag-comparison-source"
              key={source.source_id}
              aria-label={name(source.source_id)}
            >
              <h3>
                {name(source.source_id)}{" "}
                <small>
                  {source.coverage === "READY"
                    ? `${source.tags.length} 条标签`
                    : "覆盖未知"}
                </small>
              </h3>
              {source.coverage === "READY" && !source.tags.length && (
                <p>该来源没有发布标签。</p>
              )}
              {source.coverage !== "READY" && !source.tags.length && (
                <p>该来源尚无这张图的可用标签。</p>
              )}
              {[...source.tags]
                .sort(
                  (a, b) =>
                    Number(!!b.concept) - Number(!!a.concept) ||
                    (a.concept?.display_name ?? a.raw_tag).localeCompare(
                      b.concept?.display_name ?? b.raw_tag,
                      "zh-CN",
                    ),
                )
                .map(({ concept, raw_tag, category }) => {
                  const tag: TagCondition = concept
                    ? {
                        field: "canonical",
                        value: concept.slug,
                        label: concept.display_name,
                        group: "refine",
                      }
                    : {
                        field: "raw_tag",
                        value: raw_tag,
                        label: raw_tag,
                        group: "refine",
                      };
                  return (
                    <div
                      className="pvi-tag-comparison-row"
                      key={JSON.stringify([category, raw_tag])}
                    >
                      <button
                        type="button"
                        aria-label={`加入当前筛选 ${tag.label}`}
                        title={`${raw_tag} · ${category}`}
                        disabled={disabled}
                        onClick={() => onAdd(tag)}
                      >
                        {tag.label}
                      </button>
                      <button
                        type="button"
                        aria-label={`查看${tag.label}的全部图片`}
                        disabled={disabled}
                        onClick={() => onSearch(tag)}
                      >
                        仅查此标签
                      </button>
                    </div>
                  );
                })}
            </section>
          ))}
        </div>
      )}
    </aside>
  );
}
