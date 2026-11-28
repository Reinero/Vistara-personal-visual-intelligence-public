import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import {
  APIError,
  canonical,
  getSessionRevision,
  subscribeSessionRevision,
} from "../../shared/api";
import { decodeMedia, type DecodedMedia } from "./MediaScheduler";
import { chooseVariant, description, type Variant } from "./mediaTypes";
import {
  prepareRendition,
  readRenditionItem,
  waitRendition,
  RenditionJobError,
} from "./renditionReads";
import type { NavigationOrigin } from "./useBrowseNavigation";
let gridBytes = 0,
  gridObjects = 0;
const GRID_BUDGET = 64 * 1024 * 1024;
export function RenditionImage({
  assetId,
  alt,
  origin,
  size,
  dataKey = "",
}: {
  assetId: string;
  alt: string;
  origin: NavigationOrigin;
  size: number;
  dataKey?: string;
}) {
  const host = useRef<HTMLDivElement>(null);
  const canvasHost = useRef<HTMLDivElement>(null);
  const active = useRef<{
    resource: DecodedMedia;
    bytes: number;
    owner: string;
  } | null>(null);
  const [visible, setVisible] = useState(false),
    [target, setTarget] = useState(size),
    [message, setMessage] = useState("加载图片…"),
    [retry, setRetry] = useState(0),
    [shownOwner, setShownOwner] = useState("");
  const session = useSyncExternalStore(
    subscribeSessionRevision,
    getSessionRevision,
  );
  const scope = canonical(origin),
    owner = `${session}:${assetId}:${scope}:${dataKey}`;
  const latest = useRef(owner);
  latest.current = owner;
  const repair = useRef<{
    owner: string;
    recipe: "fit1600" | "fit2560";
    armed: boolean;
  } | null>(null);
  const preparation = useRef<{
    owner: string;
    recipe: "fit1600" | "fit2560";
    item: Awaited<ReturnType<typeof readRenditionItem>>;
    key: string;
    job?: string;
  } | null>(null);
  const releaseActive = () => {
    const prior = active.current;
    if (prior) {
      active.current = null;
      prior.resource.release();
      gridBytes -= prior.bytes;
      gridObjects--;
    }
  };
  useEffect(() => {
    const timer = setTimeout(() => setTarget(size), 150);
    return () => clearTimeout(timer);
  }, [size]);
  useEffect(() => {
    const observer = new IntersectionObserver(
      ([entry]) => setVisible(entry.isIntersecting),
      { rootMargin: "160px" },
    );
    if (host.current) observer.observe(host.current);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    if (!visible) releaseActive();
    return () => releaseActive();
  }, [visible, owner]);
  useEffect(() => {
    const controller = new AbortController();
    let disposed = false;
    let attemptedVariant: Variant | null = null;
    const valid = () =>
      !disposed && !controller.signal.aborted && latest.current === owner;
    async function show(
      item: Awaited<ReturnType<typeof readRenditionItem>>,
      variant: Variant,
    ) {
      if (!valid()) return;
      let d = description({ item, variant });
      if (
        gridBytes + d.width * d.height * 4 > GRID_BUDGET &&
        variant !== "preview"
      ) {
        if (active.current) {
          setMessage("当前保留较小预览");
          return;
        }
        variant = "preview";
        d = description({ item, variant });
      }
      const reservation = d.width * d.height * 4;
      if (gridObjects >= 64 || gridBytes + reservation > GRID_BUDGET)
        throw new APIError("MEDIA_BUSY", "可见图片较多，请稍后重试", 429);
      gridBytes += reservation;
      gridObjects++;
      let committed = false;
      try {
        attemptedVariant = variant;
        const decoded = await decodeMedia(
          { item, variant },
          controller.signal,
          10,
        );
        if (!valid()) {
          decoded.release();
          return;
        }
        const previous = active.current;
        decoded.image.setAttribute("alt", alt);
        decoded.image.setAttribute("aria-label", alt);
        decoded.image.style.width = "100%";
        decoded.image.style.height = "100%";
        decoded.image.style.objectFit = "contain";
        canvasHost.current?.appendChild(decoded.image);
        active.current = { resource: decoded, bytes: reservation, owner };
        committed = true;
        if (previous) {
          previous.resource.release();
          gridBytes -= previous.bytes;
          gridObjects--;
        }
        setShownOwner(owner);
        setMessage("");
      } finally {
        if (!committed) {
          gridBytes -= reservation;
          gridObjects--;
        }
      }
    }
    async function run() {
      const item = await readRenditionItem(origin, assetId, controller.signal);
      const pixels = Math.min(
        Math.max(item.width, item.height),
        target * (window.devicePixelRatio || 1),
      );
      const forced =
        repair.current?.owner === owner && repair.current.armed
          ? repair.current.recipe
          : null;
      // A READY manifest does not prove intact bytes. Explicit repair must be
      // submitted before retrying the same known-bad rendition download.
      if (!forced) await show(item, chooseVariant(item, pixels));
      else if (!active.current && item.preview.available)
        await show(item, "preview");
      if (!valid()) return;
      const needed =
        forced || (pixels > 1600 ? "fit2560" : pixels > 512 ? "fit1600" : null);
      if (needed && (forced || item.renditions?.[needed]?.state !== "READY")) {
        setMessage("正在准备更清晰的预览…");
        if (
          !preparation.current ||
          preparation.current.owner !== owner ||
          preparation.current.recipe !== needed
        )
          preparation.current = {
            owner,
            recipe: needed,
            item,
            key: crypto.randomUUID(),
          };
        const intent = preparation.current;
        intent.job ||= await prepareRendition(
          intent.item,
          intent.recipe,
          intent.key,
          controller.signal,
        );
        await waitRendition(intent.job, controller.signal);
        if (valid()) {
          const next = await readRenditionItem(
            origin,
            assetId,
            controller.signal,
          );
          await show(next, chooseVariant(next, pixels));
          if (valid()) repair.current = null;
        }
      }
    }
    if (visible) {
      setMessage(active.current ? "正在调整清晰度…" : "加载图片…");
      void run().catch((e) => {
        if (valid()) {
          const broken =
            e instanceof APIError &&
            ["RENDITION_NOT_READY", "RENDITION_CORRUPT"].includes(e.code) &&
            (attemptedVariant === "fit1600" || attemptedVariant === "fit2560");
          if (broken) {
            repair.current = {
              owner,
              recipe: attemptedVariant as "fit1600" | "fit2560",
              armed: false,
            };
            preparation.current = null;
          } else if (e instanceof RenditionJobError) preparation.current = null;
          else if (
            e instanceof APIError &&
            [401, 403, 404, 409].includes(e.status)
          ) {
            releaseActive();
            preparation.current = null;
            repair.current = null;
          }
          setMessage(
            active.current
              ? "清晰预览准备失败，保留已有图片；点击重试"
              : e instanceof APIError && e.code === "MEDIA_BUSY"
                ? "图片较多，点击重试"
                : "预览暂不可用，点击重试",
          );
        }
      });
    } else setMessage("");
    return () => {
      disposed = true;
      controller.abort();
    };
  }, [visible, target, owner, retry]);
  return (
    <div
      ref={host}
      className="rendition-image"
      aria-label={alt}
      style={{
        height: size,
        visibility:
          !visible || (active.current && shownOwner !== owner)
            ? "hidden"
            : undefined,
      }}
      onClick={(e) => {
        if (message.includes("重试")) {
          e.stopPropagation();
          if (repair.current?.owner === owner) repair.current.armed = true;
          setRetry((v) => v + 1);
        }
      }}
    >
      <div ref={canvasHost} className="rendition-canvas-host" />
      {message && (
        <span className="rendition-message" role="status">
          {message}
        </span>
      )}
    </div>
  );
}
