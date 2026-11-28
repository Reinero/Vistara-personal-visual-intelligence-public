import {
  APIError,
  canonical,
  request,
  getSessionRevision,
} from "../../shared/api";
import type { NavigationItem, NavigationOrigin } from "./useBrowseNavigation";

type Waiting = {
  session: number;
  asset: string;
  signal: AbortSignal;
  resolve: (v: NavigationItem) => void;
  reject: (e: unknown) => void;
};
const groups = new Map<
  string,
  { origin: NavigationOrigin; items: Waiting[] }
>();
let timer: ReturnType<typeof setTimeout> | null = null;
export function readRenditionItem(
  origin: NavigationOrigin,
  asset: string,
  signal: AbortSignal,
): Promise<NavigationItem> {
  return new Promise((resolve, reject) => {
    const session = getSessionRevision(),
      key = `${session}:${canonical(origin)}`;
    let group = groups.get(key);
    if (!group) {
      group = { origin, items: [] };
      groups.set(key, group);
    }
    group.items.push({ session, asset, signal, resolve, reject });
    if (!timer)
      timer = setTimeout(() => {
        timer = null;
        const work = [...groups.values()];
        groups.clear();
        void flush(work);
      }, 0);
  });
}
async function flush(work: { origin: NavigationOrigin; items: Waiting[] }[]) {
  for (const group of work) {
    const valid = group.items.filter(
      (w) => !w.signal.aborted && w.session === getSessionRevision(),
    );
    for (const w of group.items)
      if (w.signal.aborted || w.session !== getSessionRevision())
        w.reject(new APIError("MEDIA_CANCELLED", "读取已取消"));
    const ids = [...new Set(valid.map((w) => w.asset))];
    for (let start = 0; start < ids.length; start += 64) {
      const batch = ids.slice(start, start + 64),
        waiting = valid.filter((w) => batch.includes(w.asset)),
        controller = new AbortController();
      if (
        waiting.every(
          (w) => w.signal.aborted || w.session !== getSessionRevision(),
        )
      ) {
        for (const w of waiting)
          w.reject(new APIError("MEDIA_CANCELLED", "读取已取消"));
        continue;
      }
      const changed = () => {
        if (waiting.every((w) => w.signal.aborted)) controller.abort();
      };
      for (const w of waiting) w.signal.addEventListener("abort", changed);
      try {
        const result = await request<{ items: NavigationItem[] }>(
          "/api/browse/renditions/query",
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ origin: group.origin, asset_ids: batch }),
            signal: controller.signal,
          },
        );
        for (const w of waiting) {
          const item = result.items.find((i) => i.asset_id === w.asset);
          if (w.signal.aborted || w.session !== getSessionRevision())
            w.reject(new APIError("MEDIA_CANCELLED", "读取已取消"));
          else if (item) w.resolve(item);
          else
            w.reject(
              new APIError(
                "NAVIGATION_CURRENT_UNAVAILABLE",
                "图片资格已变化",
                409,
              ),
            );
        }
      } catch (error) {
        for (const w of waiting) w.reject(error);
      } finally {
        for (const w of waiting) w.signal.removeEventListener("abort", changed);
      }
    }
  }
}

export async function prepareRendition(
  item: NavigationItem,
  recipe: "fit1600" | "fit2560",
  key: string,
  signal: AbortSignal,
): Promise<string> {
  const accepted = await request<{ job_id: string }>("/api/browse/renditions", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": key },
    body: JSON.stringify({ ticket: item.media_ticket, recipe_id: recipe }),
    signal,
  });
  return accepted.job_id;
}
export class RenditionJobError extends APIError {}
export async function waitRendition(
  job: string,
  signal: AbortSignal,
): Promise<void> {
  while (!signal.aborted) {
    const value = await request<{
      state: string;
      error?: { code: string; message: string } | null;
    }>(`/api/jobs/${encodeURIComponent(job)}`, { signal });
    if (value.state === "SUCCEEDED") return;
    if (["FAILED", "CANCELLED", "PARTIAL"].includes(value.state))
      throw new RenditionJobError(
        value.error?.code || "RENDITION_FAILED",
        "预览准备未完成，可在任务中心查看或重试",
        409,
      );
    await new Promise<void>((resolve, reject) => {
      const abort = () => {
        clearTimeout(timer);
        reject(new APIError("MEDIA_CANCELLED", "读取已取消"));
      };
      const timer = setTimeout(() => {
        signal.removeEventListener("abort", abort);
        resolve();
      }, 500);
      signal.addEventListener("abort", abort, { once: true });
    });
  }
  throw new APIError("MEDIA_CANCELLED", "读取已取消");
}
