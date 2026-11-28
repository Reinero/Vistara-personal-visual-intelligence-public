import {
  useBrowseNavigation,
  navigationKey,
  type NavigationOrigin,
} from "./useBrowseNavigation";
import { useEffect, useRef, type ReactNode } from "react";
import { ArrowLeft, Copy } from "lucide-react";
import { Detail } from "../../shared/api";
import { status } from "../../shared/labels";
import { ImageViewer } from "./ImageViewer";
export function AssetDetail({
  detail: initialDetail,
  onClose,
  onNotice,
  onError,
  onSimilar,
  onTags,
  onManualAlbum,
  backLabel = "返回图库",
  navigationOrigin,
  continuous = false,
  layered = false,
  canNavigate,
  onCurrent,
  onNavigationBusy,
  tagPanel,
}: {
  detail: Detail;
  onClose: (guardChecked?: boolean) => void;
  onNotice: (message: string) => void;
  onError: (error: unknown) => void;
  onSimilar?: () => void;
  onTags?: () => void;
  onManualAlbum?: () => void;
  backLabel?: string;
  navigationOrigin?: NavigationOrigin;
  continuous?: boolean;
  layered?: boolean;
  canNavigate?: () => boolean;
  onCurrent?: (detail: Detail) => void;
  onNavigationBusy?: (busy: boolean) => void;
  tagPanel?: ReactNode;
}) {
  const enabled = continuous && !!navigationOrigin;
  const required = useRef(enabled);
  if (enabled) required.current = true;
  const browse = useBrowseNavigation(
    initialDetail,
    navigationOrigin,
    enabled,
    onError,
    canNavigate,
  );
  const detail = enabled
    ? browse.value?.detail || initialDetail
    : initialDetail;
  const busy = enabled && ["OPENING", "NAVIGATING"].includes(browse.state);
  const blocked =
    required.current && (!enabled || !browse.value || browse.state === "STALE");
  const currentAsset = useRef(detail.asset_id);
  currentAsset.current = detail.asset_id;
  const latest = useRef({ onClose, onCurrent, onNavigationBusy });
  latest.current = { onClose, onCurrent, onNavigationBusy };
  useEffect(() => {
    if (enabled && browse.value)
      latest.current.onCurrent?.(browse.value.detail);
  }, [browse.value, enabled]);
  useEffect(() => {
    latest.current.onNavigationBusy?.(busy || blocked);
  }, [busy, blocked]);
  useEffect(() => {
    if (!required.current || history.state?.assetBack) return;
    const marker = history.state?.browseNavigation || crypto.randomUUID();
    if (!history.state?.browseNavigation)
      history.pushState(
        { browseNavigation: marker },
        "",
        `/assets/${initialDetail.asset_id}`,
      );
    const back = (event: PopStateEvent) => {
      const guarded = event as PopStateEvent & {
        pviGuardDenied?: boolean;
        pviGuardChecked?: boolean;
      };
      if (guarded.pviGuardDenied) {
        history.replaceState(
          { browseNavigation: marker },
          "",
          `/assets/${currentAsset.current}`,
        );
        return;
      }
      latest.current.onClose(guarded.pviGuardChecked);
    };
    window.addEventListener("popstate", back);
    return () => window.removeEventListener("popstate", back);
  }, [required.current]);
  function close() {
    if (required.current && history.state?.browseNavigation) history.back();
    else {
      if (canNavigate && !canNavigate()) return;
      onClose(true);
    }
  }
  const fullscreenExit = useRef(Number.NEGATIVE_INFINITY);
  useEffect(() => {
    const changed = () => {
      if (!document.fullscreenElement)
        fullscreenExit.current = performance.now();
    };
    document.addEventListener("fullscreenchange", changed);
    return () => document.removeEventListener("fullscreenchange", changed);
  }, []);
  const back = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    back.current?.focus();
  }, []);
  return (
    <section
      className="detail"
      onKeyDown={(e) => {
        if (e.defaultPrevented) return;
        if (enabled) {
          const target = e.target as HTMLElement;
          const action = navigationKey(
            e.nativeEvent,
            !!target.closest("input,textarea,select,[contenteditable=true]"),
            target.getAttribute("aria-label") === "图片画布",
          );
          if (action) {
            e.preventDefault();
            if (!busy && !blocked) void browse.move(action);
            return;
          }
        }
        if (
          e.key === "Escape" &&
          performance.now() - fullscreenExit.current > 200 &&
          !e.nativeEvent.isComposing &&
          !document.fullscreenElement &&
          !e.altKey &&
          !e.ctrlKey &&
          !e.metaKey
        ) {
          e.preventDefault();
          close();
        }
      }}
    >
      <button ref={back} onClick={close}>
        <ArrowLeft />
        {backLabel}
      </button>
      {required.current && !enabled && (
        <p role="alert">连续浏览能力已停用，请返回列表。</p>
      )}
      {enabled && (
        <div className="toolbar" aria-label="连续浏览导航">
          <button
            disabled={busy || blocked || browse.value?.result.at_first}
            onClick={() => void browse.move("PREVIOUS")}
          >
            上一张
          </button>
          <button
            disabled={busy || blocked || browse.value?.result.at_last}
            onClick={() => void browse.move("NEXT")}
          >
            下一张
          </button>
          <span role="status">
            {busy
              ? "正在读取导航…"
              : `结果集 ${browse.value?.result.total_count ?? "—"} 张`}
          </span>
          {(browse.state === "STALE" || browse.state === "ERROR") && (
            <>
              <p role="alert">{browse.message}</p>
              <button
                disabled={busy}
                onClick={() => void browse.move("REFRESH")}
              >
                刷新浏览上下文
              </button>
              {browse.state === "ERROR" && (
                <button onClick={() => void browse.retry()}>重试导航</button>
              )}
            </>
          )}
        </div>
      )}
      <div className="detail-grid">
        {blocked ? (
          <p role="status">图片尚未通过导航资格核验</p>
        ) : (
          <ImageViewer
            assetId={detail.asset_id}
            width={detail.width}
            height={detail.height}
            alt={detail.display_name}
            media={enabled ? browse.value?.result.current : undefined}
            layered={layered}
            onRenditionsReady={browse.refreshMedia}
            neighbors={
              enabled && browse.value
                ? [
                    browse.value.result.previous,
                    browse.value.result.next,
                  ].filter((x): x is NonNullable<typeof x> => x !== null)
                : []
            }
            onMediaError={browse.invalidate}
          />
        )}
        <div className="panel" aria-busy={busy}>
          <h2>{detail.display_name}</h2>
          <dl>
            <dt>尺寸</dt>
            <dd>
              {detail.width} × {detail.height}
            </dd>
            <dt>格式</dt>
            <dd>{detail.format}</dd>
            <dt>导入时间</dt>
            <dd>{new Date(detail.imported_at).toLocaleString()}</dd>
            <dt>视觉索引</dt>
            <dd>
              {onSimilar
                ? "可请求相似检索；实际索引状态以查询响应为准"
                : "本次未计划"}
            </dd>
          </dl>
          <button
            disabled={!onSimilar}
            onClick={onSimilar}
            title={onSimilar ? "在本地索引中找相似图" : "编码器尚未选定"}
          >
            {onSimilar ? "找相似图" : "找相似图 · 未就绪"}
          </button>
          {onTags && <button onClick={onTags}>查看标签与纠错</button>}
          {onManualAlbum && (
            <button onClick={onManualAlbum}>加入手动相册</button>
          )}
          <h3>文件位置</h3>
          {detail.files.map((f) => (
            <div className="file" key={f.file_id}>
              <span>{f.normalized_path}</span>
              <small>{status[f.status] || f.status}</small>
              <button
                onClick={() =>
                  navigator.clipboard
                    .writeText(f.normalized_path)
                    .then(() => onNotice("路径已复制"))
                    .catch(onError)
                }
              >
                <Copy size={14} />
                复制路径
              </button>
            </div>
          ))}
          <p className="muted">原图只读；标签与相似检索按已启用能力显示。</p>
        </div>
      </div>
      {tagPanel}
    </section>
  );
}
