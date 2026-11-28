import { afterEach, expect, it, vi } from "vitest";
import { startCompressedPrefetch } from "./compressedPrefetch";
import type { NavigationItem } from "./useBrowseNavigation";
import type { MediaRequest } from "./mediaTypes";
const item = (id: string): NavigationItem => ({
  asset_id: id,
  file_id: id,
  media_ticket: id,
  media_key: id,
  width: 10,
  height: 10,
  format: "PNG",
  display_name: id,
  preview: {
    available: true,
    width: 10,
    height: 10,
    format: "PNG",
    limited: true,
  },
});
afterEach(() => vi.unstubAllGlobals());
it("two distinct neighbors request void-only compressed warming without decoding", async () => {
  const bitmap = vi.fn();
  vi.stubGlobal("createImageBitmap", bitmap);
  const ensure = vi.fn(
    async (
      _request: MediaRequest,
      _signal: AbortSignal,
      _priority: number,
    ) => {},
  );
  const task = startCompressedPrefetch(
    {
      current: item("current"),
      neighbors: [
        item("current"),
        item("previous"),
        item("previous"),
        item("next"),
        item("extra"),
      ],
      enabled: true,
      ready: true,
    },
    ensure,
  );
  await expect(task.done).resolves.toBeUndefined();
  expect(ensure).toHaveBeenCalledTimes(2);
  expect(ensure.mock.calls.map(([request]) => request.item.asset_id)).toEqual([
    "previous",
    "next",
  ]);
  for (const [request, , priority] of ensure.mock.calls) {
    expect(request.variant).toBe("preview");
    expect(priority).toBe(20);
  }
  expect(bitmap).not.toHaveBeenCalled();
});
it.each([
  { enabled: false, ready: true },
  { enabled: true, ready: false },
])(
  "disabled or uncommitted current cannot start speculative work: %j",
  async (flags) => {
    const ensure = vi.fn(async () => {});
    const task = startCompressedPrefetch(
      {
        current: item("current"),
        neighbors: [item("previous"), item("next")],
        ...flags,
      },
      ensure,
    );
    await task.done;
    task.cancel();
    expect(ensure).not.toHaveBeenCalled();
  },
);
it("cutting or disabling the window aborts both speculative reads", async () => {
  const pending: { signal: AbortSignal; resolve: () => void }[] = [];
  const ensure = vi.fn(
    (_r: MediaRequest, signal: AbortSignal) =>
      new Promise<void>((resolve) => pending.push({ signal, resolve })),
  );
  const task = startCompressedPrefetch(
    {
      current: item("current"),
      neighbors: [item("previous"), item("next")],
      enabled: true,
      ready: true,
    },
    ensure,
  );
  task.cancel();
  expect(pending).toHaveLength(2);
  expect(pending.every((p) => p.signal.aborted)).toBe(true);
  pending.forEach((p) => p.resolve());
  await expect(task.done).resolves.toBeUndefined();
});
it("a denied missing neighbor does not prevent the other speculative request from settling", async () => {
  const settled: string[] = [];
  const ensure = vi.fn(async (r: MediaRequest) => {
    if (r.item.asset_id === "previous") throw new Error("expired grant");
    settled.push(r.item.asset_id);
  });
  await expect(
    startCompressedPrefetch(
      {
        current: item("current"),
        neighbors: [item("previous"), item("next")],
        enabled: true,
        ready: true,
      },
      ensure,
    ).done,
  ).resolves.toBeUndefined();
  expect(settled).toEqual(["next"]);
});
