import { APIError, type MediaDescription } from "../../shared/api";
import type { NavigationItem } from "./useBrowseNavigation";
export type Variant = "preview" | "fit1600" | "fit2560" | "original";
export type MediaRequest = { item: NavigationItem; variant: Variant };
export const mediaPath = (r: MediaRequest) =>
  `/api/browse/media?ticket=${encodeURIComponent(r.item.media_ticket)}&variant=${r.variant}`;
export const mediaKey = (r: MediaRequest) => {
  const hash =
    r.variant === "original"
      ? "original"
      : r.variant === "preview"
        ? r.item.preview.content_hash
        : r.item.renditions?.[r.variant]?.content_hash;
  return r.item.qualification_key && hash
    ? `${r.item.qualification_key}:${hash}:${r.variant}`
    : `${r.item.media_key || r.item.media_ticket}:${r.variant}`;
};
export function description(r: MediaRequest): MediaDescription {
  const d =
    r.variant === "original"
      ? r.item
      : r.variant === "preview"
        ? r.item.preview
        : r.item.renditions?.[r.variant];
  if (
    !d ||
    (r.variant === "preview" && !r.item.preview.available) ||
    ("state" in d && d.state !== "READY") ||
    !Number.isSafeInteger(d.width) ||
    !Number.isSafeInteger(d.height) ||
    !d.width ||
    !d.height ||
    d.width < 0 ||
    d.height < 0 ||
    !d.format
  )
    throw new APIError("MEDIA_DESCRIPTION_INVALID", "媒体描述不可用", 409);
  return {
    asset_id: r.item.asset_id,
    file_id: r.item.file_id,
    variant: r.variant,
    width: d.width,
    height: d.height,
    format: d.format,
  };
}
export function encodedSize(r: MediaRequest): number | undefined {
  return r.variant === "original"
    ? r.item.original_byte_size
    : r.variant === "preview"
      ? r.item.preview.byte_size
      : r.item.renditions?.[r.variant]?.byte_size;
}
export function chooseVariant(item: NavigationItem, pixels: number): Variant {
  const choices: Variant[] = ["preview", "fit1600", "fit2560"];
  let best: Variant = "preview";
  for (const variant of choices) {
    try {
      const d = description({ item, variant });
      best = variant;
      if (Math.max(d.width, d.height) >= pixels) return variant;
    } catch {
      /* Keep an available lower rendition. */
    }
  }
  return best;
}
