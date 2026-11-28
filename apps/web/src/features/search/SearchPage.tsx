import { ConditionEditor } from "../../shared/ConditionEditor";
import {
  allSources,
  queryFields,
  SourceScope,
  useSourceState,
} from "../../shared/SourceScope";
import {
  ResultExplanation,
  type Explained,
} from "../../shared/ResultExplanation";
import { useEffect, useRef, useState } from "react";
import { Search, RefreshCw, X } from "lucide-react";
import { APIError, Asset, Library, mutate, request } from "../../shared/api";
import { LibraryScope } from "../../shared/LibraryScope";
import { PrivateImage } from "../../shared/PrivateImage";

type Hit = Asset &
  Explained & { semantic_score: number | null; visual_rank: number | null };
type Results = {
  results: Hit[];
  generation_id: string | null;
  encoder_fingerprint: string;
  warnings: string[];
  returned_count: number;
};
type IndexState = {
  items: {
    generation_id: string;
    asset_count: number;
    created_at: string;
    encoder_fingerprint: string;
  }[];
  active: { artifact_id: string | null; revision: number };
};
type Props = {
  configured: boolean;
  taxonomy?: boolean;
  libraries: Library[];
  reference: Asset | null;
  onClearReference: () => void;
  onOpen: (asset: Asset) => void;
  onJobs: () => void;
  catalogKey: string;
  onError: (e: unknown) => void;
};
export function SearchPage({
  configured,
  taxonomy = false,
  libraries,
  reference,
  onClearReference,
  onOpen,
  onJobs,
  catalogKey,
  onError,
}: Props) {
  const [text, setText] = useState("");
  const [hard, setHard] = useState(""),
    [soft, setSoft] = useState(""),
    [labelScope, setLabelScope] = useState("EFFECTIVE");
  const [scope, setScope] = useState<string[]>([]);
  const source = useSourceState(taxonomy, catalogKey, onError);
  const [prediction, setPrediction] = useState(allSources);
  const [limit, setLimit] = useState(20);
  const [results, setResults] = useState<Results | null>(null);
  const [submitted, setSubmitted] = useState("");
  const [indexes, setIndexes] = useState<IndexState>({
    items: [],
    active: { artifact_id: null, revision: 0 },
  });
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const sequence = useRef(0);
  function fail(e: unknown) {
    if (e instanceof APIError && e.code === "STALE_SESSION") return;
    onError(e);
    setMessage((e as Error).message);
  }
  async function refresh() {
    setIndexes(await request<IndexState>("/api/indexes"));
  }
  useEffect(() => {
    refresh().catch(fail);
  }, []);
  useEffect(() => {
    sequence.current++;
    setResults(null);
    setBusy(false);
    refresh().catch(fail);
  }, [catalogKey]);
  useEffect(() => {
    if (reference && configured) void submit(reference);
  }, [reference?.asset_id]);
  useEffect(
    () => () => {
      sequence.current++;
    },
    [],
  );
  const scopeValid = scope.every((id) =>
    libraries.some((l) => l.library_id === id && l.enabled),
  );
  useEffect(() => {
    if (!scopeValid) {
      sequence.current++;
      setResults(null);
      setBusy(false);
    }
  }, [scopeValid]);
  async function submit(ref = reference, selected = scope) {
    if (
      (!ref && !text.trim() && !hard.trim() && !soft.trim()) ||
      selected.some(
        (id) => !libraries.some((l) => l.library_id === id && l.enabled),
      )
    )
      return;
    const id = ++sequence.current;
    setBusy(true);
    setMessage("");
    try {
      const body = {
        ...(ref ? { asset_id: ref.asset_id } : { text }),
        top_k: limit,
        library_ids: selected,
        include_hidden: false,
        ...(hard.trim() || soft.trim()
          ? {
              filter_query: hard || null,
              tag_query: soft || null,
              ...queryFields(labelScope, prediction, source.modern),
            }
          : {}),
      };
      const data = await request<Results>(
        `/api/search/${soft.trim() || (!ref && !text.trim()) ? "hybrid" : ref ? "similar" : "visual"}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
      );
      if (id === sequence.current) {
        setResults(data);
        setSubmitted(
          (ref ? `相似图片：${ref.display_name}` : text) +
            (hard.trim() || soft.trim()
              ? ` · 已应用${labelScope === "EFFECTIVE" ? "有效标签" : labelScope === "PREDICTED" ? "模型判断" : "仅已确认"} · ${source.modern ? `${prediction.selection === "ALL_ACTIVE" ? "所有已发布来源" : prediction.source_ids.map((id) => source.names[id] || id).join("、")} / ${prediction.support}` : "旧单来源"} · 硬条件：${hard.trim() || "无"} · 标签召回：${soft.trim() || "无"}`
              : ""),
        );
      }
    } catch (e) {
      if (id === sequence.current) {
        setResults(null);
        fail(e);
      }
    } finally {
      if (id === sequence.current) setBusy(false);
    }
  }
  async function rebuild() {
    setBusy(true);
    try {
      await mutate("/api/indexes/rebuild", {});
      setMessage("索引任务已入队，完成后请刷新索引列表并显式启用。");
      onJobs();
    } catch (e) {
      fail(e);
    } finally {
      setBusy(false);
    }
  }
  async function activate(id: string) {
    setBusy(true);
    try {
      await mutate(`/api/indexes/${id}/activate`, {
        expected_index_revision: indexes.active.revision,
      });
      await refresh();
      setResults(null);
      setMessage("已启用本地实验索引；领域质量尚未通过人工评测。");
    } catch (e) {
      fail(e);
      await refresh().catch(fail);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section aria-label="视觉搜索">
      <div className="panel">
        <h2>
          视觉搜索 <small>本地实验模式</small>
        </h2>
        {!configured ? (
          <p>
            尚未配置本地编码器。启用 vision
            可选依赖并设置经过校验的模型路径后重启；不会自动下载或上传图片。
          </p>
        ) : null}
        {taxonomy && (
          <>
            <select
              aria-label="搜索标签范围"
              value={labelScope}
              onChange={(e) => setLabelScope(e.target.value)}
            >
              <option value="EFFECTIVE">有效标签（含预测）</option>
              <option value="CONFIRMED">仅已确认</option>
              {source.modern && <option value="PREDICTED">仅模型判断</option>}
            </select>
            <SourceScope
              value={prediction}
              onChange={setPrediction}
              labelScope={labelScope}
              onLabelScope={setLabelScope}
              source={source}
              disabled={busy}
            />
            <ConditionEditor
              predictionScope={prediction}
              modern={source.modern}
              label="搜索硬筛选条件"
              value={hard}
              onChange={setHard}
              scope={labelScope}
              libraryIds={scope}
              disabled={busy}
              onError={fail}
            />
            <ConditionEditor
              predictionScope={prediction}
              modern={source.modern}
              label="标签召回条件"
              value={soft}
              onChange={setSoft}
              scope={labelScope}
              libraryIds={scope}
              disabled={busy}
              onError={fail}
            />
          </>
        )}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <div className="toolbar">
            <LibraryScope
              libraries={libraries}
              value={scope}
              label="搜索图库范围"
              onApply={(ids) => {
                setScope(ids);
                sequence.current++;
                setResults(null);
                setBusy(false);
                if (configured) void submit(reference, ids);
              }}
            />
            <select
              aria-label="最多返回"
              value={limit}
              onChange={(e) => setLimit(Number(e.target.value))}
            >
              {[20, 50, 100].map((n) => (
                <option key={n} value={n}>
                  最多 {n} 张
                </option>
              ))}
            </select>
            {reference ? (
              <span className="reference-chip">
                参考图：{reference.display_name}
                <button
                  type="button"
                  aria-label="移除参考图"
                  onClick={onClearReference}
                >
                  <X />
                </button>
              </span>
            ) : (
              <input
                className="search-input"
                aria-label="画面描述"
                placeholder="例如：蓝色天空下的白色建筑"
                value={text}
                onChange={(e) => setText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && e.nativeEvent.isComposing)
                    e.preventDefault();
                }}
              />
            )}
            <button
              className="primary"
              disabled={
                ((!!reference || !!text.trim()) && !configured) ||
                busy ||
                !scopeValid ||
                (!reference && !text.trim() && !hard.trim() && !soft.trim())
              }
            >
              <Search />
              {busy ? "处理中…" : "搜索"}
            </button>
          </div>
        </form>
        <p className="muted">
          查询草稿仅保留在本次会话，刷新页面后需重新输入。
        </p>
        <p className="muted">
          候选模型的语义质量尚未通过人工基准。启用标签后支持硬筛选与混合排序；偏好重排未启用。
        </p>
        <details>
          <summary>
            索引管理 · {indexes.active.artifact_id ? "已启用" : "尚无活动索引"}
          </summary>
          <div className="toolbar">
            <button disabled={!configured || busy} onClick={rebuild}>
              构建全库索引
            </button>
            <button disabled={busy} onClick={() => refresh().catch(fail)}>
              <RefreshCw />
              刷新索引
            </button>
          </div>
          {indexes.items.map((i) => (
            <div className="library-row" key={i.generation_id}>
              <div>
                <strong>{i.asset_count} 张图片</strong>
                <p>
                  {i.generation_id.slice(0, 8)} ·{" "}
                  {new Date(i.created_at).toLocaleString()}
                </p>
              </div>
              <button
                disabled={
                  busy ||
                  !configured ||
                  indexes.active.artifact_id === i.generation_id
                }
                onClick={() => activate(i.generation_id)}
              >
                {indexes.active.artifact_id === i.generation_id
                  ? "当前使用"
                  : "启用此索引"}
              </button>
            </div>
          ))}
        </details>
      </div>
      {!scopeValid && (
        <p role="alert">
          已选图库已停用或不可用，请重新应用图库范围；不会自动扩大搜索范围。
        </p>
      )}
      {message && (
        <div className="notice" role="alert">
          {message}
        </div>
      )}
      {results ? (
        <>
          <div className="summary">
            <span>
              返回 {results.returned_count} 张 · {submitted}
            </span>
            <span>
              索引 {results.generation_id?.slice(0, 8) || "未使用视觉通道"}
            </span>
          </div>
          <div className="gallery">
            {results.results.map((hit) => (
              <article key={hit.asset_id}>
                <button
                  className="asset"
                  data-asset-id={hit.asset_id}
                  key={hit.asset_id}
                  onClick={() => onOpen(hit)}
                >
                  <div className="thumb">
                    <PrivateImage
                      assetId={hit.asset_id}
                      alt={hit.display_name}
                    />
                  </div>
                  <div className="asset-caption">
                    <span>
                      {hit.visual_rank}. {hit.display_name}
                    </span>
                    <small>
                      余弦相似度 {hit.semantic_score?.toFixed(3) ?? "未使用"} ·
                      非喜欢概率
                    </small>
                  </div>
                </button>
                {hit.matched_evidence && <ResultExplanation hit={hit} />}
              </article>
            ))}
          </div>
          {results.returned_count === 0 && (
            <div className="empty">当前范围内没有可检索图片。</div>
          )}
        </>
      ) : (
        <div className="empty">
          <Search size={40} />
          <h2>
            {configured ? "输入描述或从详情查找相似图" : "视觉编码器尚未就绪"}
          </h2>
          <p>结果来自本机模型和已发布索引，不使用模拟分数。</p>
        </div>
      )}
    </section>
  );
}
