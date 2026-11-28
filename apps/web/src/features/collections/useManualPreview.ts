import { useEffect, useRef, useState } from "react";
import { APIError, request, type Detail } from "../../shared/api";
import type { Album, Member } from "./manualTypes";

/** Read-only V03 view. A preview never changes the parent album's editable draft. */
export function useManualPreview({
  album,
  members,
  allowed,
  route,
  dataKey,
  onError,
  fallbackFocus,
}: {
  album: Album | null;
  members: Member[];
  allowed: boolean;
  route: string;
  dataKey: string;
  onError: (error: unknown) => void;
  fallbackFocus: () => void;
}) {
  const [value, setValue] = useState<{ detail: Detail; stamp: string } | null>(
    null,
  );
  const [opening, setOpening] = useState(false),
    [notice, setNotice] = useState("");
  const stamp = JSON.stringify([
    route,
    album?.album_id,
    album?.revision,
    album?.store_id,
    allowed,
    dataKey,
  ]);
  const latest = useRef({ stamp, allowed, members });
  latest.current = { stamp, allowed, members };
  const sequence = useRef(0),
    controller = useRef<AbortController | null>(null);
  const buttons = useRef(new Map<string, HTMLButtonElement>());
  const back = useRef<{ asset: string; scroll: number } | null>(null);
  useEffect(() => {
    sequence.current++;
    controller.current?.abort();
    controller.current = null;
    setValue(null);
    setOpening(false);
    setNotice("");
    return () => {
      sequence.current++;
      controller.current?.abort();
      controller.current = null;
    };
  }, [stamp]);
  const detail = allowed && value?.stamp === stamp ? value.detail : null;
  function close() {
    sequence.current++;
    controller.current?.abort();
    controller.current = null;
    setValue(null);
    setOpening(false);
    const origin = back.current;
    requestAnimationFrame(() => {
      const button = origin ? buttons.current.get(origin.asset) : null;
      if (button?.isConnected && !button.disabled) {
        button.focus({ preventScroll: true });
        window.scrollTo(0, origin!.scroll);
      } else fallbackFocus();
    });
  }
  useEffect(() => {
    if (!detail) return;
    const escape = (event: KeyboardEvent) => {
      if (
        event.key !== "Escape" ||
        event.defaultPrevented ||
        event.isComposing ||
        event.altKey ||
        event.ctrlKey ||
        event.metaKey ||
        document.fullscreenElement ||
        !latest.current.allowed ||
        latest.current.stamp !== stamp
      )
        return;
      // Native fullscreen exit may leave focus on body rather than inside AssetDetail.
      event.preventDefault();
      close();
    };
    window.addEventListener("keydown", escape);
    return () => window.removeEventListener("keydown", escape);
  }, [detail?.asset_id, stamp]);
  async function open(assetId: string) {
    if (
      !album ||
      !allowed ||
      opening ||
      !members.some(
        (m) => m.asset_id === assetId && m.eligibility === "AVAILABLE",
      )
    )
      return;
    const origin = {
      id: album.album_id,
      revision: album.revision,
      store: album.store_id,
      stamp,
    };
    const own = ++sequence.current,
      abort = new AbortController();
    controller.current?.abort();
    controller.current = abort;
    back.current = { asset: assetId, scroll: window.scrollY };
    setOpening(true);
    setNotice("");
    const current = () =>
      own === sequence.current &&
      latest.current.allowed &&
      latest.current.stamp === origin.stamp &&
      latest.current.members.some(
        (m) => m.asset_id === assetId && m.eligibility === "AVAILABLE",
      );
    const checkAlbum = async () => {
      const a = await request<Album>(`/api/manual-albums/${origin.id}`, {
        signal: abort.signal,
      });
      if (
        a.album_id !== origin.id ||
        a.store_id !== origin.store ||
        a.kind !== "MANUAL" ||
        a.state !== "ACTIVE" ||
        a.revision !== origin.revision ||
        a.counts_status !== "READY"
      )
        throw new APIError(
          "ALBUM_PREVIEW_CHANGED",
          "相册状态或版本已变化，请刷新相册与成员后再预览",
          409,
        );
    };
    try {
      await checkAlbum();
      if (!current()) return;
      const asset = await request<Detail>(`/api/assets/${assetId}`, {
        signal: abort.signal,
      });
      if (!current()) return;
      if (
        asset.asset_id !== assetId ||
        asset.hidden ||
        !asset.files.some((f) => f.status === "AVAILABLE")
      )
        throw new APIError(
          "ASSET_PREVIEW_UNAVAILABLE",
          "图片已隐藏或不可用，不能从当前相册显示预览",
          409,
        );
      // An archive can happen while the asset read is in flight without changing the global catalog key.
      await checkAlbum();
      if (!current()) return;
      setValue({ detail: asset, stamp: origin.stamp });
    } catch (e) {
      if (current()) onError(e);
    } finally {
      if (own === sequence.current) {
        controller.current = null;
        setOpening(false);
      }
    }
  }
  return {
    detail,
    opening,
    notice,
    setNotice,
    open,
    close,
    buttonRef: (id: string, node: HTMLButtonElement | null) => {
      if (node) buttons.current.set(id, node);
      else buttons.current.delete(id);
    },
  };
}
