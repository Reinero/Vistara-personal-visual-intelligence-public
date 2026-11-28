import { afterEach, expect, it, vi } from "vitest";
import { setToken } from "../../shared/api";
import { readRenditionItem } from "./renditionReads";
const origin = { kind: "CATALOG" as const, filters: {} };
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});
it("does not send queued private origin under a replacement session", async () => {
  vi.useFakeTimers();
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  setToken("queued-old");
  const result = readRenditionItem(
    origin,
    "old-asset",
    new AbortController().signal,
  );
  const rejected = expect(result).rejects.toMatchObject({
    code: "MEDIA_CANCELLED",
  });
  setToken("queued-new");
  await vi.runAllTimersAsync();
  await rejected;
  expect(fetcher).not.toHaveBeenCalled();
});
it("coalesces duplicate visible assets but rejects a cancelled consumer", async () => {
  vi.useFakeTimers();
  const fetcher = vi.fn(
    async () => new Response(JSON.stringify({ items: [{ asset_id: "a" }] })),
  );
  vi.stubGlobal("fetch", fetcher);
  setToken("batch-session");
  const controller = new AbortController();
  const cancelled = readRenditionItem(origin, "a", controller.signal);
  const first = readRenditionItem(origin, "a", new AbortController().signal);
  const second = readRenditionItem(origin, "a", new AbortController().signal);
  const rejected = expect(cancelled).rejects.toMatchObject({
    code: "MEDIA_CANCELLED",
  });
  controller.abort();
  await vi.runAllTimersAsync();
  await rejected;
  expect(await first).toEqual({ asset_id: "a" });
  expect(await second).toEqual({ asset_id: "a" });
  expect(fetcher).toHaveBeenCalledTimes(1);
});
