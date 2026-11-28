import { startCompressedPrefetch } from "./compressedPrefetch";
import {
  qualifiedMediaCache,
  mediaQueue,
} from "../../shared/qualifiedMediaCache";
import {
  chooseVariant,
  description,
  mediaKey,
  type Variant,
  type MediaRequest,
} from "./mediaTypes";
import {
  prepareRendition,
  waitRendition,
  RenditionJobError,
} from "./renditionReads";
import { viewerMediaScheduler } from "./MediaScheduler";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { NavigationItem } from "./useBrowseNavigation";
import { APIError, imageBlob } from "../../shared/api";

function stableMetrics<T extends Record<string, number>>(
  previous: T,
  next: T,
): T {
  return Object.keys(next).every((key) => previous[key] === next[key])
    ? previous
    : next;
}

export function ImageViewer({
  assetId,
  width,
  height,
  alt,
  media,
  neighbors = [],
  layered = false,
  onRenditionsReady,
  onMediaError,
}: {
  assetId: string;
  width: number;
  height: number;
  alt: string;
  media?: NavigationItem;
  neighbors?: NavigationItem[];
  layered?: boolean;
  onRenditionsReady?: () => void | Promise<void>;
  onMediaError?: (e: unknown) => void;
}) {
  const scheduler = useRef(viewerMediaScheduler);
  const [prefetch, setPrefetch] = useState(true);
  const [metrics, setMetrics] = useState(scheduler.current.stats());
  const [cacheMetrics, setCacheMetrics] = useState(qualifiedMediaCache.stats());
  const [queueMetrics, setQueueMetrics] = useState({
    active: mediaQueue.active,
    peak: mediaQueue.peak,
  });
  const decoded = useRef<HTMLImageElement | HTMLCanvasElement | null>(null);
  const surface = useRef<HTMLDivElement>(null);
  const neighborRef = useRef(neighbors);
  neighborRef.current = neighbors;
  useEffect(() => {
    const timer = window.setInterval(() => {
      const viewer = scheduler.current!.stats();
      const cache = qualifiedMediaCache.stats();
      const queue = { active: mediaQueue.active, peak: mediaQueue.peak };
      setMetrics((previous) => stableMetrics(previous, viewer));
      setCacheMetrics((previous) => stableMetrics(previous, cache));
      setQueueMetrics((previous) => stableMetrics(previous, queue));
    }, 100);
    return () => {
      clearInterval(timer);
      scheduler.current?.clear();
    };
  }, []);
  const mediaIdentity = `${assetId}:${media?.qualification_key || media?.media_key || media?.media_ticket || "legacy"}`;
  const [originalRequest, setOriginalRequest] = useState<string | null>(null);
  const requestedOriginal = originalRequest === mediaIdentity;
  const limitedOriginal = useRef(false);
  const errorRef = useRef(onMediaError);
  errorRef.current = onMediaError;
  useEffect(() => {
    limitedOriginal.current = false;
    setOriginalRequest(null);
  }, [mediaIdentity]);
  const viewport = useRef<HTMLDivElement>(null);
  const full = useRef<HTMLDivElement>(null);
  const [fullscreen, setFullscreen] = useState(false);
  useEffect(() => {
    const changed = () =>
      setFullscreen(document.fullscreenElement === full.current);
    document.addEventListener("fullscreenchange", changed);
    return () => document.removeEventListener("fullscreenchange", changed);
  }, []);
  const requestOwner = `${mediaIdentity}:${requestedOriginal ? "original" : "preview"}`;
  const [loaded, setLoaded] = useState<{
    owner: string;
    url: string;
    original: boolean;
    request?: MediaRequest;
  } | null>(null);
  const source = (
    layered
      ? loaded?.owner.startsWith(mediaIdentity + ":")
      : loaded?.owner === requestOwner
  )
    ? loaded!.url
    : "";
  const original = Boolean(source && loaded?.original);
  const loadedRef = useRef(loaded);
  loadedRef.current = loaded;
  const readyRef = useRef(onRenditionsReady);
  readyRef.current = onRenditionsReady;
  const displayTransform = useRef({ width, height, scale: 1, alt });
  const rendered = useRef({ owner: requestOwner, source });
  rendered.current = { owner: requestOwner, source };
  const ownsRenderedImage = () =>
    rendered.current.owner === requestOwner &&
    rendered.current.source === source &&
    !!source;
  const [message, setMessage] = useState("");
  const [fit, setFit] = useState(true);
  const [scale, setScale] = useState(1);
  const [qualityPixels, setQualityPixels] = useState(512);
  const [prepareState, setPrepareState] = useState<{
    message: string;
    failed: boolean;
    terminal: boolean;
    repair?: "fit1600" | "fit2560";
    retryRead?: boolean;
  } | null>(null);
  const [prepareRetry, setPrepareRetry] = useState(0);
  const [mediaRetry, setMediaRetry] = useState(0);
  const [repairRequest, setRepairRequest] = useState<{
    owner: string;
    recipe: "fit1600" | "fit2560";
  } | null>(null);
  const prepareIntent = useRef<{
    owner: string;
    recipe: "fit1600" | "fit2560";
    item: NavigationItem;
    key: string;
    job?: string;
  } | null>(null);
  const [size, setSize] = useState({ width: 1, height: 1 });
  const drag = useRef<{
    x: number;
    y: number;
    left: number;
    top: number;
  } | null>(null);
  useEffect(() => {
    const observer = new ResizeObserver(([entry]) =>
      setSize({
        width: entry.contentRect.width,
        height: entry.contentRect.height,
      }),
    );
    if (viewport.current) observer.observe(viewport.current);
    return () => observer.disconnect();
  }, []);
  const fitNatural = Math.min(size.width / width, size.height / height);
  const targetPixels = Math.min(
    Math.max(width, height),
    Math.ceil(
      Math.max(width, height) *
        (fit ? fitNatural : scale) *
        (window.devicePixelRatio || 1),
    ),
  );
  const variant: Variant = requestedOriginal
    ? "original"
    : layered && media
      ? chooseVariant(media, qualityPixels)
      : "preview";
  const needed =
    layered && media && qualityPixels > 512
      ? qualityPixels > 1600
        ? "fit2560"
        : "fit1600"
      : null;
  useLayoutEffect(() => {
    setFit(true);
    setScale(1);
    setQualityPixels(512);
    anchor.current = { x: 0.5, y: 0.5 };
  }, [assetId]);
  useLayoutEffect(() => {
    decoded.current?.remove();
    decoded.current = null;
    setLoaded(null);
    return () => {
      decoded.current?.remove();
      decoded.current = null;
    };
  }, [mediaIdentity]);
  useEffect(() => {
    const timer = setTimeout(() => setQualityPixels(targetPixels), 150);
    return () => clearTimeout(timer);
  }, [targetPixels, assetId]);
  useEffect(() => {
    const repair =
      repairRequest?.owner === mediaIdentity ? repairRequest.recipe : null;
    const recipe = repair || needed;
    if (
      !layered ||
      !media ||
      !recipe ||
      (!repair && media.renditions?.[recipe]?.state === "READY")
    ) {
      setPrepareState(null);
      return;
    }
    const controller = new AbortController();
    let active = true;
    if (
      !prepareIntent.current ||
      prepareIntent.current.owner !== mediaIdentity ||
      prepareIntent.current.recipe !== recipe
    )
      prepareIntent.current = {
        owner: mediaIdentity,
        recipe,
        item: media,
        key: crypto.randomUUID(),
      };
    const intent = prepareIntent.current;
    setPrepareState({
      message: "正在准备适配屏幕的预览，已有图片可继续浏览。",
      failed: false,
      terminal: false,
    });
    void (async () => {
      intent.job ||= await prepareRendition(
        intent.item,
        intent.recipe,
        intent.key,
        controller.signal,
      );
      await waitRendition(intent.job, controller.signal);
      if (active) {
        await readyRef.current?.();
        if (active) {
          setRepairRequest(null);
          setPrepareState(null);
          setMediaRetry((v) => v + 1);
        }
      }
    })().catch((e) => {
      if (active) {
        setPrepareState({
          message: "清晰预览准备未完成，可重试或在任务中心查看。",
          failed: true,
          terminal: e instanceof RenditionJobError,
        });
        if (
          e instanceof APIError &&
          [
            "NAVIGATION_STALE",
            "ASSET_CONTENT_CHANGED",
            "ASSET_FILE_MISSING",
            "CAPABILITY_DISABLED",
          ].includes(e.code)
        )
          errorRef.current?.(e);
      }
    });
    return () => {
      active = false;
      controller.abort();
    };
  }, [
    layered,
    mediaIdentity,
    media?.media_ticket,
    needed,
    media?.renditions?.[needed || "fit1600"]?.state,
    prepareRetry,
    repairRequest,
  ]);
  useEffect(() => {
    const controller = new AbortController();
    let url = "";
    let disposed = false;
    if (!layered) setLoaded(null);
    setMessage(layered && loadedRef.current ? "正在调整清晰度…" : "");
    if (!layered) {
      setFit(!requestedOriginal);
      setScale(1);
      anchor.current = { x: 0.5, y: 0.5 };
    }
    async function load() {
      if (media) {
        if (variant === "preview" && !media.preview.available) {
          scheduler.current.clear();
          setMetrics(scheduler.current.stats());
          setMessage("当前没有可用预览，请返回或刷新。");
          return;
        }
        const resource = await scheduler.current!.window(
          { item: media, variant },
          layered ? [] : neighborRef.current,
          layered ? false : prefetch,
          layered ? loadedRef.current?.request : undefined,
        );
        if (disposed) return;
        decoded.current = resource.image;
        url = resource.url;
        const transform = displayTransform.current;
        resource.image.setAttribute("alt", transform.alt);
        resource.image.setAttribute("aria-label", transform.alt);
        resource.image.style.width = `${transform.width * transform.scale}px`;
        resource.image.style.height = `${transform.height * transform.scale}px`;
        surface.current?.appendChild(resource.image);
        setLoaded({
          owner: `${mediaIdentity}:${variant}`,
          url,
          original: requestedOriginal,
          request: { item: media, variant },
        });
        setMetrics(scheduler.current!.stats());
        setMessage(
          requestedOriginal
            ? ""
            : limitedOriginal.current
              ? "原图超出资源预算，当前仅支持预览。"
              : layered
                ? `屏幕预览 · ${description({ item: media, variant }).width}×${description({ item: media, variant }).height}；原图按需读取。`
                : "当前显示预览；原尺寸需显式读取原图。",
        );
        return;
      }
      let isOriginal = true;
      try {
        url = await imageBlob(
          `/api/assets/${assetId}/content`,
          controller.signal,
        );
      } catch {
        if (disposed) return;
        isOriginal = false;
        setMessage("原文件当前不可用，显示缩略图；原尺寸与缩放不可用。");
        url = await imageBlob(
          `/api/assets/${assetId}/thumbnail`,
          controller.signal,
        );
      }
      if (disposed) URL.revokeObjectURL(url);
      else {
        setLoaded({ owner: requestOwner, url, original: isOriginal });
      }
    }
    load().catch((e) => {
      if (!disposed) {
        if (
          media &&
          requestedOriginal &&
          e instanceof APIError &&
          e.code === "MEDIA_RESOURCE_LIMIT"
        ) {
          limitedOriginal.current = true;
          setOriginalRequest(null);
          setFit(true);
          setMessage("原图超出资源预算，当前仅支持预览。");
        } else {
          setMessage("图片暂不可用");
          if (
            layered &&
            media &&
            variant !== "original" &&
            e instanceof APIError &&
            [
              "RENDITION_NOT_READY",
              "RENDITION_CORRUPT",
              "MEDIA_CACHE_BUSY",
              "MEDIA_BUSY",
            ].includes(e.code)
          ) {
            const broken =
              (variant === "fit1600" || variant === "fit2560") &&
              ["RENDITION_NOT_READY", "RENDITION_CORRUPT"].includes(e.code);
            setPrepareState({
              message: broken
                ? "清晰预览不可用，保留已有图片；可重新准备。"
                : "媒体读取暂不可用，保留已有图片；可重试读取。",
              failed: true,
              terminal: broken,
              repair: broken ? (variant as "fit1600" | "fit2560") : undefined,
              retryRead: !broken,
            });
          } else if (media) errorRef.current?.(e);
        }
      }
    });
    return () => {
      disposed = true;
      controller.abort();
      if (media) {
        if (!layered) {
          decoded.current?.remove();
          decoded.current = null;
        }
      } else if (url) URL.revokeObjectURL(url);
    };
  }, [
    assetId,
    media?.media_ticket,
    requestedOriginal,
    prefetch,
    variant,
    layered,
    mediaRetry,
  ]);
  const neighborGrantKey = JSON.stringify(
    neighbors.map((item) => [
      mediaKey({ item, variant: "preview" }),
      item.media_ticket,
      item.preview.available,
    ]),
  );
  useEffect(() => {
    const task = startCompressedPrefetch({
      current: media,
      neighbors: neighborRef.current,
      enabled: layered && prefetch && !requestedOriginal,
      ready: Boolean(
        source &&
        loaded?.owner === `${mediaIdentity}:${variant}` &&
        loaded.request?.item.media_ticket === media?.media_ticket,
      ),
    });
    return task.cancel;
  }, [
    layered,
    prefetch,
    requestedOriginal,
    mediaIdentity,
    media?.media_ticket,
    variant,
    loaded,
    source,
    neighborGrantKey,
  ]);
  const displayWidth =
    !layered && media && !original ? media.preview.width || width : width;
  const displayHeight =
    !layered && media && !original ? media.preview.height || height : height;
  const actualScale = fit
    ? Math.min(
        !layered && media && !original ? 1 : Number.POSITIVE_INFINITY,
        size.width / displayWidth,
        size.height / displayHeight,
      )
    : scale;
  displayTransform.current = {
    width: displayWidth,
    height: displayHeight,
    scale: actualScale,
    alt,
  };
  const anchor = useRef({ x: 0.5, y: 0.5 });
  function zoom(value: number) {
    const box = viewport.current;
    if (box)
      anchor.current = {
        x:
          (box.scrollLeft + box.clientWidth / 2) / Math.max(1, box.scrollWidth),
        y:
          (box.scrollTop + box.clientHeight / 2) /
          Math.max(1, box.scrollHeight),
      };
    setScale(Math.min(4, Math.max(0.1, value)));
    setFit(false);
  }
  useEffect(() => {
    const box = viewport.current;
    if (box) {
      box.scrollLeft = box.scrollWidth * anchor.current.x - box.clientWidth / 2;
      box.scrollTop =
        box.scrollHeight * anchor.current.y - box.clientHeight / 2;
    }
  }, [actualScale]);
  useEffect(() => {
    const box = viewport.current;
    const wheel = (e: WheelEvent) => {
      if (e.ctrlKey && (original || (layered && !!media))) {
        e.preventDefault();
        zoom(actualScale * (e.deltaY < 0 ? 1.1 : 1 / 1.1));
      }
    };
    box?.addEventListener("wheel", wheel, { passive: false });
    return () => box?.removeEventListener("wheel", wheel);
  }, [actualScale, original]);
  useEffect(() => {
    if (!media || !source || !decoded.current || !surface.current) return;
    const image = decoded.current;
    image.setAttribute("alt", alt);
    image.setAttribute("aria-label", alt);
    image.style.width = `${displayWidth * actualScale}px`;
    image.style.height = `${displayHeight * actualScale}px`;
    surface.current.appendChild(image);
  }, [source, actualScale, displayWidth, displayHeight, alt, media]);
  return (
    <div
      ref={full}
      className="image-viewer"
      data-cache-bytes={cacheMetrics.bytes}
      data-cache-reserved-bytes={cacheMetrics.reserved}
      data-cache-entries={cacheMetrics.entries}
      data-cache-reserved-entries={cacheMetrics.reservedEntries}
      data-cache-peak-bytes={cacheMetrics.peakBytes}
      data-cache-peak-entries={cacheMetrics.peakEntries}
      data-cache-hits={cacheMetrics.hits}
      data-cache-misses={cacheMetrics.misses}
      data-cache-singleflight-hits={cacheMetrics.singleFlightHits}
      data-cache-blob-creations={cacheMetrics.blobCreations}
      data-cache-prefetch-hits={cacheMetrics.prefetchHits}
      data-media-queue-active={queueMetrics.active}
      data-media-queue-peak={queueMetrics.peak}
      data-media-objects={metrics.objects}
      data-media-bytes={metrics.bytes}
      data-media-operations={metrics.operations}
      data-media-peak-bytes={metrics.peakBytes}
      data-media-peak-objects={metrics.peakObjects}
      data-media-peak-operations={metrics.peakOperations}
    >
      <div
        ref={viewport}
        className="original zoom-viewport"
        tabIndex={0}
        aria-label="图片画布"
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing || e.altKey || e.metaKey || e.ctrlKey)
            return;
          if (
            (original || (layered && media)) &&
            ["+", "=", "-"].includes(e.key)
          ) {
            e.preventDefault();
            zoom(actualScale * (e.key === "-" ? 1 / 1.25 : 1.25));
          }
        }}
        onDoubleClick={() => {
          if (original || (layered && media)) fit ? zoom(1) : setFit(true);
          else if (media) setOriginalRequest(mediaIdentity);
        }}
        onPointerDown={(e) => {
          if (e.button !== 0) return;
          const box = e.currentTarget;
          box.focus();
          box.setPointerCapture(e.pointerId);
          drag.current = {
            x: e.clientX,
            y: e.clientY,
            left: box.scrollLeft,
            top: box.scrollTop,
          };
        }}
        onPointerMove={(e) => {
          if (drag.current) {
            e.currentTarget.scrollLeft =
              drag.current.left - e.clientX + drag.current.x;
            e.currentTarget.scrollTop =
              drag.current.top - e.clientY + drag.current.y;
          }
        }}
        onPointerUp={() => {
          drag.current = null;
        }}
        onPointerCancel={() => {
          drag.current = null;
        }}
      >
        <div
          ref={surface}
          className="zoom-surface"
          style={{
            width: Math.max(size.width, displayWidth * actualScale),
            height: Math.max(size.height, displayHeight * actualScale),
          }}
        >
          {source && !media ? (
            <img
              draggable={false}
              src={source}
              alt={alt}
              onLoad={(e) => {
                if (!ownsRenderedImage()) return;
                if (
                  media &&
                  (e.currentTarget.naturalWidth !== displayWidth ||
                    e.currentTarget.naturalHeight !== displayHeight)
                ) {
                  URL.revokeObjectURL(source);
                  setLoaded(null);
                  errorRef.current?.(
                    new APIError(
                      "MEDIA_DESCRIPTION_INVALID",
                      "解码尺寸与媒体描述不一致",
                      409,
                    ),
                  );
                }
              }}
              onError={() => {
                if (!ownsRenderedImage()) return;
                if (media) {
                  URL.revokeObjectURL(source);
                  setLoaded(null);
                  errorRef.current?.(
                    new APIError(
                      "MEDIA_DESCRIPTION_INVALID",
                      "媒体解码失败",
                      409,
                    ),
                  );
                } else setMessage("图片无法解码，请返回后重试。");
              }}
              style={{
                width: displayWidth * actualScale,
                height: displayHeight * actualScale,
              }}
            />
          ) : !source ? (
            <span>加载图片…</span>
          ) : null}
        </div>
      </div>
      <div className="toolbar zoom-controls">
        <button
          disabled={!document.fullscreenEnabled}
          onClick={() => {
            void (
              document.fullscreenElement
                ? document.exitFullscreen()
                : full.current!.requestFullscreen()
            ).catch(() => setMessage("当前环境不允许全屏，请使用画布缩放。"));
          }}
        >
          {fullscreen ? "退出全屏" : "全屏查看"}
        </button>
        <button
          disabled={(!original && !(layered && media)) || actualScale <= 0.1}
          onClick={() => zoom(actualScale / 1.25)}
          aria-label="缩小图片"
        >
          −
        </button>
        <output aria-label="缩放比例">{Math.round(actualScale * 100)}%</output>
        <button
          disabled={(!original && !(layered && media)) || actualScale >= 4}
          onClick={() => zoom(actualScale * 1.25)}
          aria-label="放大图片"
        >
          +
        </button>
        <button onClick={() => setFit(true)}>适应画布</button>
        <button
          disabled={!original && !media}
          onClick={() => {
            if (media && !original) {
              if (layered && media.original_supported === false) {
                setMessage("原图超出资源预算，当前仅支持预览。");
                return;
              }
              setFit(false);
              setScale(1);
              setOriginalRequest(mediaIdentity);
            } else zoom(1);
          }}
        >
          原尺寸
        </button>
      </div>
      {media && (
        <label>
          <input
            type="checkbox"
            checked={prefetch}
            onChange={(e) => setPrefetch(e.target.checked)}
          />
          预加载相邻预览
        </label>
      )}
      {prepareState && (
        <div role={prepareState.failed ? "alert" : "status"}>
          {prepareState.message}
          {prepareState.failed && (
            <button
              onClick={() => {
                if (prepareState.retryRead) {
                  setPrepareState(null);
                  setMediaRetry((v) => v + 1);
                  return;
                }
                if (prepareState.terminal) prepareIntent.current = null;
                if (prepareState.repair)
                  setRepairRequest({
                    owner: mediaIdentity,
                    recipe: prepareState.repair,
                  });
                setPrepareRetry((v) => v + 1);
              }}
            >
              重试准备清晰预览
            </button>
          )}
        </div>
      )}
      {message && <p role="status">{message}</p>}
    </div>
  );
}
