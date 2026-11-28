import { ConditionEditor } from "../../shared/ConditionEditor";
import {
  allSources,
  queryFields,
  SourceScope,
  useSourceState,
} from "../../shared/SourceScope";
import { BasicFilterFields } from "./BasicFilterFields";
import type { CSSProperties } from "react";
import { RenditionImage } from "./RenditionImage";
import { ThumbnailSizeControl, useThumbnailSize } from "./ThumbnailSizeControl";
import { qualifiedMediaCache } from "../../shared/qualifiedMediaCache";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  APIError,
  Asset,
  Detail,
  Library,
  canonical,
  request,
} from "../../shared/api";
import { PrivateImage } from "../../shared/PrivateImage";
import { AssetDetail } from "./AssetDetail";
import {
  OrganizationPanel,
  pendingOrganizationAsset,
} from "./OrganizationPanel";
import {
  useFixedSelection,
  type LoadedPage,
  type SelectionContext,
} from "./useFixedSelection";

export type Row = Asset & {
  file_id: string;
  relative_path: string;
  display_path: string;
  size: number;
  mtime_ns: number;
  favorite: boolean;
};
export type Query = {
  library_ids: string[];
  directory: string | null;
  recursive: boolean;
  path_text: string;
  formats: string[];
  favorite: boolean | null;
  sort: string;
  min_bytes: number | null;
  max_bytes: number | null;
  min_width: number | null;
  max_width: number | null;
  min_height: number | null;
  max_height: number | null;
  modified_from: string | null;
  modified_before: string | null;
};
export const defaults = (): Query => ({
  library_ids: [],
  directory: null,
  recursive: true,
  path_text: "",
  formats: [],
  favorite: null,
  sort: "imported_desc",
  min_bytes: null,
  max_bytes: null,
  min_width: null,
  max_width: null,
  min_height: null,
  max_height: null,
  modified_from: null,
  modified_before: null,
});
type Results = {
  items: Row[];
  total_count: number;
  next_cursor: string | null;
  store_id: string;
  catalog: number;
  asset_user: number;
};
export function BrowsePage({
  libraries,
  continuous = false,
  layered = false,
  onError,
  guard,
  combined = false,
  taxonomy = false,
  catalogKey = "",
  collections = false,
  onSaveQuery,
  fixedEnabled = false,
  batchEnabled = false,
  manualEnabled = false,
  selectionId = null,
  navigate,
}: {
  libraries: Library[];
  continuous?: boolean;
  layered?: boolean;
  onError: (e: unknown) => void;
  guard: (fn: (() => boolean) | null) => void;
  combined?: boolean;
  taxonomy?: boolean;
  catalogKey?: string;
  collections?: boolean;
  onSaveQuery?: (query: {
    filters: Query;
    filter_query: string;
    query_schema_version: number;
    label_scope: string;
    prediction_scope?: object | null;
  }) => void;
  fixedEnabled?: boolean;
  batchEnabled?: boolean;
  manualEnabled?: boolean;
  selectionId?: string | null;
  navigate: (route: string) => void;
}) {
  const source = useSourceState(combined && taxonomy, catalogKey, onError);
  const [tagText, setTagText] = useState("");
  const [labelScope, setLabelScope] = useState("EFFECTIVE");
  const [prediction, setPrediction] = useState(allSources);
  const [appliedTags, setAppliedTags] = useState({
    filter_query: "",
    ...queryFields("EFFECTIVE", allSources(), false),
  });
  const tagsRef = useRef(appliedTags);
  tagsRef.current = appliedTags;
  const [unknownCount, setUnknownCount] = useState(0);
  const tagDraft = {
    filter_query: tagText,
    ...queryFields(labelScope, prediction, source.modern),
  };
  const tagChanged =
    combined &&
    (tagText !== appliedTags.filter_query ||
      (Boolean(tagText.trim()) &&
        canonical(tagDraft) !== canonical(appliedTags)));
  const [thumbnailSize, setThumbnailSize] = useThumbnailSize();
  const [draft, setDraft] = useState<Query>(defaults),
    [applied, setApplied] = useState<Query>(defaults);
  const [rows, setRows] = useState<Row[]>([]),
    [next, setNext] = useState<string | null>(null),
    [total, setTotal] = useState<number | null>(null);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [message, setMessage] = useState(""),
    [layout, setLayout] = useState("grid");
  const [compact, setCompact] = useState(false);
  const [selectionContext, setSelectionContext] =
      useState<SelectionContext | null>(null),
    [lastPage, setLastPage] = useState<LoadedPage | null>(null);
  const [opening, setOpening] = useState(false);
  const [returnChecking, setReturnChecking] = useState(false);
  const [dirBusy, setDirBusy] = useState(false),
    [dirRetry, setDirRetry] = useState<string | null>(null);
  const restoreFocus = useRef(false),
    heading = useRef<HTMLHeadingElement>(null);
  const [recovering, setRecovering] = useState<string | null>(
    pendingOrganizationAsset,
  );
  const [detail, setDetail] = useState<Detail | null>(null),
    [dirs, setDirs] = useState<{ name: string; relative_path: string }[]>([]),
    [dirNext, setDirNext] = useState<string | null>(null),
    [dirError, setDirError] = useState("");
  const reads = useRef(0),
    dirReads = useRef(0),
    detailReads = useRef(0),
    alive = useRef(true),
    detailRef = useRef(detail);
  detailRef.current = detail;
  const appliedRef = useRef(applied);
  appliedRef.current = applied;
  const rowsRef = useRef(rows);
  rowsRef.current = rows;
  const canLeave = useRef<(() => boolean) | null>(null),
    savedScroll = useRef(0),
    lastFocus = useRef<string | null>(null);
  const panelGuard = useCallback((fn: (() => boolean) | null) => {
    canLeave.current = fn;
  }, []);
  const fixed = useFixedSelection({
    enabled: fixedEnabled,
    batchEnabled,
    manualEnabled,
    tagBatchEnabled: combined && taxonomy,
    explicitOnly: combined && Boolean(appliedTags.filter_query.trim()),
    layered,
    rows,
    query: applied,
    context: selectionContext,
    page: lastPage,
    total,
    readBusy: busy,
    readError: Boolean(error),
    selectionId,
    navigate,
    onError,
    libraries,
  });
  const detailReturnPath = useRef<string | null>(null);
  const fixedOperate = useRef(fixed.canOperate);
  fixedOperate.current = fixed.canOperate;
  const fixedLeave = useRef(fixed.canLeave);
  fixedLeave.current = fixed.canLeave;
  useEffect(() => {
    alive.current = true;
    guard(
      () =>
        (canLeave.current ? canLeave.current() : true) &&
        (detailRef.current && location.pathname === detailReturnPath.current
          ? fixedOperate.current()
          : fixedLeave.current()),
    );
    return () => {
      alive.current = false;
      reads.current++;
      dirReads.current++;
      detailReads.current++;
      guard(null);
    };
  }, [guard]);
  function fail(e: unknown) {
    setError((e as Error).message);
    onError(e);
  }
  async function load(
    cursor: string | null = null,
    query = appliedRef.current,
  ) {
    const own = ++reads.current;
    setBusy(true);
    setError("");
    try {
      const readPage = (at: string | null) =>
        request<Results & { unknown_count?: number }>(
          combined && tagsRef.current.filter_query.trim()
            ? "/api/browse/query"
            : "/api/browse/assets",
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(
              combined && tagsRef.current.filter_query.trim()
                ? { filters: query, ...tagsRef.current, cursor: at, limit: 30 }
                : { ...query, cursor: at, limit: 30 },
            ),
          },
        );
      let result = await readPage(cursor);
      let usedCursor = cursor;
      const collected = [...result.items];
      const target = cursor ? 0 : Math.max(30, rowsRef.current.length);
      while (!cursor && result.next_cursor && collected.length < target) {
        if (own !== reads.current || !alive.current) return;
        usedCursor = result.next_cursor;
        result = await readPage(usedCursor);
        collected.push(...result.items);
      }
      if (own !== reads.current || !alive.current) return;
      setRows((old) => (cursor ? [...old, ...collected] : collected));
      setReturnChecking(false);
      setNext(result.next_cursor);
      setTotal(result.total_count);
      setUnknownCount(result.unknown_count || 0);
      setSelectionContext(
        typeof result.store_id === "string" &&
          Number.isSafeInteger(result.catalog) &&
          Number.isSafeInteger(result.asset_user)
          ? {
              store_id: result.store_id,
              catalog: result.catalog,
              asset_user: result.asset_user,
            }
          : null,
      );
      setLastPage({
        ids: result.items.map((r) => r.asset_id),
        cursor: usedCursor,
        limit: 30,
      });
    } catch (e) {
      if (own === reads.current && alive.current) {
        if (e instanceof APIError && e.code === "CURSOR_STALE") setNext(null);
        fail(e);
      }
    } finally {
      if (own === reads.current && alive.current) setBusy(false);
    }
  }
  async function directories(cursor: string | null = null) {
    const own = ++dirReads.current;
    setDirError("");
    if (applied.library_ids.length !== 1) {
      setDirs([]);
      setDirNext(null);
      setDirBusy(false);
      return;
    }
    setDirBusy(true);
    setDirError("");
    try {
      const result = await request<{
        items: { name: string; relative_path: string }[];
        next_cursor: string | null;
      }>(
        `/api/browse/directories?library_id=${encodeURIComponent(applied.library_ids[0])}&directory=${encodeURIComponent(applied.directory || "")}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      if (own !== dirReads.current || !alive.current) return;
      setDirs((old) => (cursor ? [...old, ...result.items] : result.items));
      setDirNext(result.next_cursor);
      setDirRetry(null);
    } catch (e) {
      if (own === dirReads.current && alive.current) {
        setDirError((e as Error).message);
        const stale = e instanceof APIError && e.code === "CURSOR_STALE";
        setDirRetry(stale ? null : cursor);
        if (stale) setDirNext(null);
        onError(e);
      }
    } finally {
      if (own === dirReads.current && alive.current) setDirBusy(false);
    }
  }
  useEffect(() => {
    setRows([]);
    setTotal(null);
    setSelectionContext(null);
    setLastPage(null);
    setNext(null);
    void load(null, applied);
    setDirs([]);
    setDirNext(null);
    setDirRetry(null);
    void directories();
    return () => {
      reads.current++;
      dirReads.current++;
    };
  }, [applied, combined]);
  async function open(id: string) {
    if (opening) return;
    if (!fixed.canOperate()) return;
    if (canLeave.current && !canLeave.current()) return;
    const own = ++detailReads.current;
    setOpening(true);
    const position = window.scrollY;
    try {
      const result = await request<Detail>(`/api/assets/${id}`);
      if (own !== detailReads.current || !alive.current) return;
      if (result.hidden && pendingOrganizationAsset() !== id) {
        setRows((old) => old.filter((row) => row.asset_id !== id));
        setTotal(null);
        setNext(null);
        throw new APIError("ASSET_HIDDEN", "图片已隐藏，请刷新浏览结果", 409);
      }
      if (!detailRef.current) {
        savedScroll.current = position;
        detailReturnPath.current = continuous ? location.pathname : null;
      }
      lastFocus.current = id;
      setDetail(result);
      setMessage("");
    } catch (e) {
      if (own === detailReads.current && alive.current) fail(e);
    } finally {
      if (own === detailReads.current && alive.current) setOpening(false);
    }
  }
  function close(guardChecked = false) {
    if (!guardChecked && canLeave.current && !canLeave.current()) return;
    detailReads.current++;
    setOpening(false);
    setRecovering(null);
    setDetail(null);
    restoreFocus.current = true;
    if (continuous) {
      setReturnChecking(true);
      void load();
    }
  }
  useEffect(() => {
    if (detail || recovering || busy || returnChecking || !restoreFocus.current)
      return;
    restoreFocus.current = false;
    requestAnimationFrame(() => {
      window.scrollTo(0, savedScroll.current);
      (
        document.querySelector<HTMLButtonElement>(
          `button[data-browse-asset="${lastFocus.current}"]`,
        ) || heading.current
      )?.focus();
    });
  }, [detail, recovering, busy, rows, returnChecking]);
  function apply(query: Query, tags = appliedTags) {
    if (canLeave.current && !canLeave.current()) return;
    fixed.beforeQuery(
      query,
      () => {
        detailReads.current++;
        setOpening(false);
        setRecovering(null);
        setDetail(null);
        qualifiedMediaCache.clear();
        tagsRef.current = tags;
        setAppliedTags(tags);
        setTagText(tags.filter_query);
        setDraft(query);
        setApplied({ ...query });
      },
      canonical(tags) !== canonical(appliedTags),
    );
  }
  const index = rows.findIndex((r) => r.asset_id === detail?.asset_id);
  const invalidRange =
    (["bytes", "width", "height"] as const).some(
      (k) =>
        draft[`min_${k}`] !== null &&
        draft[`max_${k}`] !== null &&
        draft[`min_${k}`]! > draft[`max_${k}`]!,
    ) ||
    Boolean(
      draft.modified_from &&
      draft.modified_before &&
      draft.modified_from >= draft.modified_before,
    );
  const size = (n: number) =>
    n < 1024
      ? `${n} B`
      : n < 1024 ** 2
        ? `${(n / 1024).toFixed(1)} KiB`
        : `${(n / 1024 ** 2).toFixed(1)} MiB`;
  return (
    <section aria-label="浏览与整理" className="browse-page">
      <h2 ref={heading} tabIndex={-1}>
        浏览与整理
      </h2>
      <p>仅浏览已入库图片，不扫描磁盘；收藏与备注不依赖模型。</p>
      {error && <p role="alert">{error}</p>}
      {message && <p role="status">{message}</p>}
      <div hidden={Boolean(detail || recovering)}>{fixed.panel}</div>
      {(detail || recovering) && (
        <>
          {!continuous && (
            <div className="toolbar">
              <button
                disabled={opening || index <= 0}
                onClick={() => void open(rows[index - 1].asset_id)}
              >
                上一张
              </button>
              <button
                disabled={opening || index < 0 || index >= rows.length - 1}
                onClick={() => void open(rows[index + 1].asset_id)}
              >
                下一张
              </button>
              <span>连续浏览当前已加载结果，{rows.length} 张</span>
            </div>
          )}
          {recovering ? (
            <div className="panel">
              <p>正在恢复图片 {recovering} 的收藏备注操作；不读取图片预览。</p>
              <button onClick={() => close()}>返回浏览结果</button>
            </div>
          ) : detail!.hidden ? (
            <div className="panel">
              <p>图片已隐藏，仅恢复收藏备注操作，不显示图片。</p>
              <button onClick={() => close()}>返回浏览结果</button>
            </div>
          ) : (
            <AssetDetail
              detail={detail!}
              continuous={continuous}
              layered={layered}
              navigationOrigin={
                combined && appliedTags.filter_query.trim()
                  ? { kind: "QUERY", filters: applied, ...appliedTags }
                  : { kind: "CATALOG", filters: applied }
              }
              canNavigate={() =>
                (!canLeave.current || canLeave.current()) && fixed.canOperate()
              }
              onCurrent={setDetail}
              onNavigationBusy={setOpening}
              onClose={close}
              onError={onError}
              onNotice={setMessage}
              onManualAlbum={
                manualEnabled && !detail!.hidden
                  ? () => {
                      if (
                        (!canLeave.current || canLeave.current()) &&
                        fixed.canLeave()
                      )
                        navigate(`manual-albums/asset/${detail!.asset_id}`);
                    }
                  : undefined
              }
              backLabel="返回浏览结果"
            />
          )}
          {opening && <p role="status">正在切换图片，整理输入暂时锁定。</p>}
          <fieldset disabled={opening} className="organization-edit-lock">
            <OrganizationPanel
              key={recovering || detail!.asset_id}
              assetId={recovering || detail!.asset_id}
              onError={onError}
              onSaved={() => {
                void load();
              }}
              guard={panelGuard}
            />
          </fieldset>
        </>
      )}
      {returnChecking && !detail && !recovering && (
        <div role="status">
          {busy ? (
            "正在核验浏览结果…"
          ) : (
            <>
              <span>浏览结果核验失败，旧缩略图暂不显示。</span>
              <button onClick={() => void load()}>重新核验浏览结果</button>
            </>
          )}
        </div>
      )}
      {(continuous || (!detail && !recovering)) && (
        <div hidden={Boolean(detail || recovering || returnChecking)}>
          <form
            className="panel"
            onSubmit={(e) => {
              e.preventDefault();
              if (!invalidRange)
                apply(draft, combined ? tagDraft : appliedTags);
            }}
          >
            <fieldset
              className="browse-filter-lock"
              disabled={fixed.locked || fixed.changing}
            >
              <BasicFilterFields
                draft={draft}
                setDraft={setDraft}
                libraries={libraries}
              />
              <p>修改时间按本地时区输入，不代表创作时间。</p>
              {(canonical(draft) !== canonical(applied) || tagChanged) && (
                <p role="status">
                  筛选草稿尚未应用；列表和固定选择仍依据已应用条件。
                </p>
              )}
              {invalidRange && (
                <p role="alert">筛选上下限无效，请核对字节、尺寸或修改时间。</p>
              )}
              <p>
                各基础字段AND；文件条件始终匹配同一个副本。标签条件与基础筛选同时满足才命中。
              </p>
              {combined && taxonomy && (
                <>
                  <select
                    aria-label="浏览标签范围"
                    value={labelScope}
                    onChange={(e) => setLabelScope(e.target.value)}
                  >
                    <option value="EFFECTIVE">有效标签（含预测）</option>
                    <option value="CONFIRMED">仅已确认</option>
                    {source.modern && (
                      <option value="PREDICTED">仅模型判断</option>
                    )}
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
                    label="浏览标签条件"
                    value={tagText}
                    onChange={setTagText}
                    libraryIds={draft.library_ids}
                    scope={labelScope}
                    predictionScope={prediction}
                    modern={source.modern}
                    disabled={busy}
                    onError={onError}
                  />
                </>
              )}
              {combined && !taxonomy && (
                <p>
                  标签模块已关闭，仍可应用基础筛选；已有标签条件不会静默忽略，请显式清空。
                </p>
              )}
              <button
                className="primary"
                disabled={
                  busy ||
                  invalidRange ||
                  (combined &&
                    Boolean(tagText.trim()) &&
                    (!taxonomy || !source.ready))
                }
              >
                应用浏览条件
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  setLabelScope("EFFECTIVE");
                  setPrediction(allSources());
                  apply(defaults(), {
                    filter_query: "",
                    ...queryFields("EFFECTIVE", allSources(), source.modern),
                  });
                }}
              >
                清空浏览条件
              </button>
            </fieldset>
          </form>
          {combined && (
            <div className="panel">
              <p>
                已应用标签：{appliedTags.filter_query || "无（仅基础筛选）"} ·
                未知 {unknownCount} 张（未知不作为NOT负例）。
              </p>
              {collections && onSaveQuery && (
                <button
                  disabled={
                    busy ||
                    Boolean(error) ||
                    total === null ||
                    fixed.locked ||
                    fixed.changing
                  }
                  onClick={() => {
                    if (fixed.canLeave())
                      onSaveQuery({ filters: applied, ...appliedTags });
                  }}
                >
                  将已应用条件保存为智能相册
                </button>
              )}
            </div>
          )}
          <div className="panel">
            <h3>已入库目录：{applied.directory ?? "不限目录"}</h3>
            <p>仅列出可见且可读图片所在目录。选择单个图库后可导航。</p>
            {dirError && (
              <p role="alert">
                目录读取失败：{dirError}
                <button
                  disabled={dirBusy}
                  onClick={() => void directories(dirRetry)}
                >
                  重试目录
                </button>
              </p>
            )}
            {applied.library_ids.length === 1 && (
              <>
                <button
                  disabled={fixed.locked || fixed.changing}
                  onClick={() => apply({ ...applied, directory: "" })}
                >
                  库根目录
                </button>
                <button
                  disabled={
                    fixed.locked || fixed.changing || !applied.directory
                  }
                  onClick={() =>
                    apply({
                      ...applied,
                      directory: applied
                        .directory!.split("/")
                        .slice(0, -1)
                        .join("/"),
                    })
                  }
                >
                  目录上一级
                </button>
                <label>
                  <input
                    type="checkbox"
                    disabled={fixed.locked || fixed.changing}
                    checked={applied.recursive}
                    onChange={(e) =>
                      apply({ ...applied, recursive: e.target.checked })
                    }
                  />
                  包含子目录图片
                </label>
                {dirs.map((d) => (
                  <button
                    key={d.relative_path}
                    disabled={fixed.locked || fixed.changing}
                    onClick={() =>
                      apply({ ...applied, directory: d.relative_path })
                    }
                  >
                    打开目录 {d.name}
                  </button>
                ))}
                {dirNext && (
                  <button
                    disabled={dirBusy}
                    onClick={() => void directories(dirNext)}
                  >
                    更多已入库目录
                  </button>
                )}
              </>
            )}
          </div>
          <div className="toolbar">
            <strong>
              {total === null ? "数量待查询" : `${total} 张匹配图片`} · 已加载{" "}
              {rows.length}
            </strong>
            <label>
              显示方式
              <select
                aria-label="浏览显示方式"
                value={layout}
                onChange={(e) => setLayout(e.target.value)}
              >
                <option value="grid">网格</option>
                <option value="list">列表</option>
              </select>
            </label>
            <button disabled={busy} onClick={() => void load()}>
              刷新浏览结果
            </button>
          </div>
          {busy && <p role="status">正在读取已入库图片…</p>}
          {!busy && !error && total === 0 && (
            <p>当前条件没有图片；不会自动扩大筛选范围。</p>
          )}
          <label>
            <input
              type="checkbox"
              checked={compact}
              onChange={(e) => setCompact(e.target.checked)}
            />
            紧凑缩略图
          </label>
          {layered && (
            <ThumbnailSizeControl
              value={thumbnailSize}
              onChange={setThumbnailSize}
            />
          )}
          <div
            style={
              layered
                ? ({
                    "--grid-preview-size": `${thumbnailSize}px`,
                    ...(layout === "grid"
                      ? {
                          gridTemplateColumns: `repeat(auto-fill,minmax(min(100%,${thumbnailSize}px),1fr))`,
                        }
                      : {}),
                  } as CSSProperties)
                : undefined
            }
            className={
              layout === "grid"
                ? `browse-grid ${compact ? "compact" : ""}`
                : "browse-list"
            }
          >
            {rows.map((row) => (
              <div className="browse-entry" key={row.asset_id}>
                {fixedEnabled && (
                  <label>
                    <input
                      type="checkbox"
                      aria-label={`选择图片 ${row.display_name}`}
                      checked={fixed.isSelected(row.asset_id)}
                      disabled={!fixed.canToggle}
                      onChange={() => {}}
                      onClick={(e) => fixed.toggle(row.asset_id, e.shiftKey)}
                    />
                    选择
                  </label>
                )}
                <button
                  className="browse-card"
                  data-browse-asset={row.asset_id}
                  onClick={() => void open(row.asset_id)}
                >
                  {layered ? (
                    <RenditionImage
                      assetId={row.asset_id}
                      alt={row.display_name}
                      size={thumbnailSize}
                      origin={
                        combined && appliedTags.filter_query.trim()
                          ? { kind: "QUERY", filters: applied, ...appliedTags }
                          : { kind: "CATALOG", filters: applied }
                      }
                      dataKey={`${selectionContext?.catalog}:${selectionContext?.asset_user}`}
                    />
                  ) : (
                    <PrivateImage
                      assetId={row.asset_id}
                      alt={row.display_name}
                    />
                  )}
                  <span>
                    {row.favorite ? "★ " : ""}
                    {row.display_name}
                    <small>
                      {row.relative_path} · {size(row.size)} · {row.width}×
                      {row.height} · {row.format}
                    </small>
                    <small>
                      修改：{new Date(row.mtime_ns / 1e6).toLocaleString()}
                    </small>
                  </span>
                </button>
              </div>
            ))}
          </div>
          {next && (
            <button disabled={busy} onClick={() => void load(next)}>
              加载更多浏览结果
            </button>
          )}
        </div>
      )}
    </section>
  );
}
