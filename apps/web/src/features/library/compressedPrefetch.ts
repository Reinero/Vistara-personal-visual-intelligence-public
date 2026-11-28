import { qualifiedMediaCache } from "../../shared/qualifiedMediaCache";
import { mediaKey, type MediaRequest } from "./mediaTypes";
import type { NavigationItem } from "./useBrowseNavigation";

type Ensure = (
  request: MediaRequest,
  signal: AbortSignal,
  priority: number,
) => Promise<void>;
/** Speculative neighbors reserve compressed bytes only. The current decoded
 * image must already be committed; these jobs never acquire pixel slots. */
export function startCompressedPrefetch(
  window: {
    current?: NavigationItem;
    neighbors: NavigationItem[];
    enabled: boolean;
    ready: boolean;
  },
  ensure: Ensure = (r, signal, priority) =>
    qualifiedMediaCache.prefetch(r, signal, priority),
): { cancel: () => void; done: Promise<void> } {
  const controller = new AbortController();
  const requests: MediaRequest[] = [];
  const keys = new Set<string>();
  if (window.enabled && window.ready && window.current)
    for (const item of window.neighbors) {
      if (item.asset_id === window.current.asset_id || !item.preview.available)
        continue;
      const request: MediaRequest = { item, variant: "preview" },
        key = mediaKey(request);
      if (keys.has(key)) continue;
      keys.add(key);
      requests.push(request);
      if (requests.length === 2) break;
    }
  const done = Promise.all(
    requests.map(async (request) => {
      try {
        if (controller.signal.aborted) return;
        await ensure(request, controller.signal, 20);
      } catch {
        // A neighbor failure cannot acknowledge or invalidate the current image.
        // Navigating to that image will perform its own fresh qualification.
      }
    }),
  ).then(() => {});
  return { cancel: () => controller.abort(), done };
}
