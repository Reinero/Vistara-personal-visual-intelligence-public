import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import {
  APIError,
  Detail,
  canonical,
  getSessionRevision,
  subscribeSessionRevision,
  request,
} from "../../shared/api";

export type NavigationOrigin =
  | {
      kind: "QUERY";
      filters: object;
      filter_query: string;
      query_schema_version: number;
      label_scope: string;
      prediction_scope?: object | null;
      expected_projection_id?: string;
      expected_source_set_id?: string;
      expected_tag_aliases_revision?: number;
    }
  | { kind: "CATALOG"; filters: object }
  | {
      kind: "MANUAL_ALBUM";
      album_id: string;
      expected_album_revision: number;
      visibility: "VISIBLE";
    }
  | { kind: "SMART_ALBUM"; album_id: string; expected_album_revision: number };
export type NavigationItem = {
  qualification_key?: string;
  original_byte_size?: number;
  original_supported?: boolean;
  renditions?: Partial<
    Record<
      "fit1600" | "fit2560",
      {
        state: "READY" | "MISSING" | "BROKEN";
        recipe_id: string;
        recipe_key: string;
        width?: number;
        height?: number;
        format?: string;
        byte_size?: number;
        content_hash?: string;
      }
    >
  >;
  asset_id: string;
  file_id: string;
  width: number;
  height: number;
  format: string;
  display_name: string;
  media_ticket: string;
  media_key?: string;
  preview: {
    byte_size?: number;
    content_hash?: string;
    available: boolean;
    width: number | null;
    height: number | null;
    format: string | null;
    limited: boolean | null;
  };
};
export type NavigationResult = {
  read_revision?: string;
  version: 1;
  context: string;
  current: NavigationItem;
  previous: NavigationItem | null;
  next: NavigationItem | null;
  at_first: boolean;
  at_last: boolean;
  total_count: number;
};
export type NavigationAction =
  "PREVIOUS" | "NEXT" | "FIRST" | "LAST" | "REFRESH";
export function navigationKey(
  event: {
    key: string;
    isComposing: boolean;
    altKey: boolean;
    ctrlKey: boolean;
    metaKey: boolean;
    shiftKey: boolean;
  },
  editing: boolean,
  canvas: boolean,
): NavigationAction | null {
  if (
    editing ||
    event.isComposing ||
    event.altKey ||
    event.ctrlKey ||
    event.metaKey ||
    event.shiftKey
  )
    return null;
  if (event.key === "ArrowLeft") return "PREVIOUS";
  if (event.key === "ArrowRight") return "NEXT";
  if (canvas && event.key === "Home") return "FIRST";
  if (canvas && event.key === "End") return "LAST";
  return null;
}

export function useBrowseNavigation(
  initial: Detail,
  origin: NavigationOrigin | undefined,
  enabled: boolean,
  onError: (e: unknown) => void,
  canLeave?: () => boolean,
) {
  const session = useSyncExternalStore(
    subscribeSessionRevision,
    getSessionRevision,
  );
  const entrySession = useRef(session);
  const sessionValid = session === entrySession.current;
  const [value, setValue] = useState<{
    result: NavigationResult;
    detail: Detail;
  } | null>(null);
  const [state, setState] = useState("OPENING"),
    [message, setMessage] = useState("");
  const current = useRef(value),
    sequence = useRef(0),
    active = useRef<AbortController | null>(null);
  const intent = useRef<NavigationAction | "OPEN">("OPEN");
  const originRef = useRef(origin),
    enabledRef = useRef(enabled);
  enabledRef.current = enabled && sessionValid;
  const callbacks = useRef({ onError, canLeave });
  callbacks.current = { onError, canLeave };
  current.current = value;
  const originKey = origin ? canonical(origin) : "";
  async function move(action: NavigationAction | "OPEN") {
    if (
      !enabledRef.current ||
      !originRef.current ||
      active.current ||
      (action !== "OPEN" &&
        callbacks.current.canLeave &&
        !callbacks.current.canLeave())
    )
      return;
    const own = ++sequence.current,
      epoch = getSessionRevision(),
      controller = new AbortController();
    active.current = controller;
    intent.current = action;
    setState(current.current ? "NAVIGATING" : "OPENING");
    setMessage("");
    const valid = () =>
      own === sequence.current &&
      !controller.signal.aborted &&
      epoch === getSessionRevision() &&
      enabledRef.current;
    try {
      let source = originRef.current;
      if (
        action === "REFRESH" &&
        (source.kind === "MANUAL_ALBUM" || source.kind === "SMART_ALBUM")
      ) {
        const album = await request<{ revision: number; state: string }>(
          `/api/${source.kind === "MANUAL_ALBUM" ? "manual-albums" : "albums"}/${source.album_id}`,
          { signal: controller.signal },
        );
        if (!valid()) return;
        if (album.state !== "ACTIVE")
          throw new APIError("NAVIGATION_STALE", "相册已归档，请返回列表", 409);
        source = { ...source, expected_album_revision: album.revision };
      }
      const result = await request<NavigationResult>("/api/browse/navigation", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify({
          version: 1,
          action,
          origin: source,
          current_asset_id:
            current.current?.result.current.asset_id || initial.asset_id,
          ...(action !== "OPEN" && action !== "REFRESH"
            ? { context: current.current?.result.context }
            : {}),
        }),
      });
      if (!valid()) return;
      const detail = await request<Detail>(
        `/api/assets/${encodeURIComponent(result.current.asset_id)}`,
        { signal: controller.signal },
      );
      if (!valid()) return;
      if (detail.asset_id !== result.current.asset_id || detail.hidden)
        throw new APIError(
          "NAVIGATION_CURRENT_UNAVAILABLE",
          "图片资格已变化，请刷新",
          409,
        );
      originRef.current = source;
      const next = { result, detail };
      current.current = next;
      setValue(next);
      setState("READY");
      if (history.state?.assetBack || history.state?.browseNavigation)
        history.replaceState(
          history.state,
          "",
          `/assets/${encodeURIComponent(detail.asset_id)}`,
        );
    } catch (error) {
      if (!valid()) return;
      const fatal =
        error instanceof APIError &&
        [401, 403, 404, 409, 503].includes(error.status);
      setState(fatal ? "STALE" : "ERROR");
      setMessage(
        fatal
          ? "结果集或图片资格已变化，请显式刷新或返回列表。"
          : "导航读取失败，可重试原动作。",
      );
      callbacks.current.onError(error);
    } finally {
      if (own === sequence.current) active.current = null;
    }
  }
  useEffect(() => {
    originRef.current = origin;
    current.current = null;
    setValue(null);
    if (enabled && origin && sessionValid) void move("OPEN");
    else if (!sessionValid) {
      setState("STALE");
      setMessage("会话已变化，请返回列表重新打开。");
    }
    return () => {
      sequence.current++;
      active.current?.abort();
      active.current = null;
    };
    // Initial asset is deliberately fixed for this mounted entry; moving must not re-open.
  }, [enabled, originKey, session]);
  return {
    value: sessionValid ? value : null,
    state: sessionValid ? state : "STALE",
    message: sessionValid ? message : "会话已变化，请返回列表重新打开。",
    move,
    retry: () => move(intent.current),
    refreshMedia: async () => {
      const snapshot = current.current,
        origin = originRef.current,
        epoch = getSessionRevision(),
        own = sequence.current;
      if (!snapshot || !origin || !enabledRef.current || active.current) return;
      try {
        const result = await request<{
          read_revision: string;
          items: NavigationItem[];
        }>("/api/browse/renditions/query", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            origin,
            asset_ids: [snapshot.detail.asset_id],
            usage: "VIEWER",
          }),
        });
        if (
          own !== sequence.current ||
          current.current !== snapshot ||
          epoch !== getSessionRevision() ||
          !enabledRef.current
        )
          return;
        const item = result.items.find(
          (i) => i.asset_id === snapshot.detail.asset_id,
        );
        if (!item || result.read_revision !== snapshot.result.read_revision)
          throw new APIError("NAVIGATION_STALE", "结果集已改变，请刷新", 409);
        const next = {
          ...snapshot,
          result: { ...snapshot.result, current: item },
        };
        current.current = next;
        setValue(next);
      } catch (error) {
        if (
          own === sequence.current &&
          current.current === snapshot &&
          epoch === getSessionRevision() &&
          enabledRef.current
        ) {
          if (
            error instanceof APIError &&
            [401, 403, 404, 409, 503].includes(error.status)
          ) {
            setState("STALE");
            setMessage("结果集已改变，请刷新");
          }
          callbacks.current.onError(error);
          throw error;
        }
      }
    },
    invalidate: (e: unknown) => {
      sequence.current++;
      active.current?.abort();
      active.current = null;
      setState("STALE");
      setMessage("媒体资格已失效，请刷新或返回列表。");
      callbacks.current.onError(e);
    },
  };
}
