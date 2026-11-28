import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { decodeMedia, type MediaRequest } from "./MediaScheduler";
import {
  qualifiedMediaCache,
  type MediaLease,
} from "../../shared/qualifiedMediaCache";
const request: MediaRequest = {
  variant: "preview",
  item: {
    asset_id: "a",
    file_id: "f",
    media_key: "k",
    media_ticket: "t",
    width: 20,
    height: 10,
    format: "PNG",
    display_name: "test",
    preview: {
      available: true,
      width: 20,
      height: 10,
      format: "PNG",
      limited: true,
    },
  },
};
let releaseLease = vi.fn<() => void>();
let bitmap: { width: number; height: number; close: ReturnType<typeof vi.fn> };
let transfer: ReturnType<typeof vi.fn>,
  canvas: {
    width: number;
    height: number;
    remove: ReturnType<typeof vi.fn>;
    setAttribute: ReturnType<typeof vi.fn>;
    dataset: Record<string, string>;
    getContext: ReturnType<typeof vi.fn>;
  };
beforeEach(() => {
  releaseLease = vi.fn<() => void>();
  vi.spyOn(qualifiedMediaCache, "acquire").mockImplementation(async () => ({
    blob: new Blob(["test"]),
    url: "blob:decoded-test",
    key: "lease",
    release: releaseLease,
  }));
  bitmap = { width: 20, height: 10, close: vi.fn() };
  transfer = vi.fn();
  canvas = {
    width: 300,
    height: 150,
    remove: vi.fn(),
    setAttribute: vi.fn(),
    dataset: {},
    getContext: vi.fn(() => ({ transferFromImageBitmap: transfer })),
  };
  vi.stubGlobal("document", { createElement: vi.fn(() => canvas) });
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      throw new Error("decoder must not fetch blob URL under CSP");
    }),
  );
  vi.stubGlobal(
    "createImageBitmap",
    vi.fn(async () => bitmap),
  );
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
it("transfers the same oriented bitmap without a second draw buffer and releases canvas backing", async () => {
  const result = await decodeMedia(request, new AbortController().signal);
  expect(createImageBitmap).toHaveBeenCalledWith(expect.any(Blob), {
    imageOrientation: "from-image",
  });
  expect(transfer).toHaveBeenCalledWith(bitmap);
  expect(bitmap.close).toHaveBeenCalledTimes(1);
  expect(result.image).toBe(canvas);
  expect(fetch).not.toHaveBeenCalled();
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();
  expect(canvas.width).toBe(20);
  expect(canvas.height).toBe(10);
  expect(releaseLease).toHaveBeenCalledTimes(1);
  result.release();
  expect(canvas.width).toBe(0);
  expect(canvas.height).toBe(0);
  expect(canvas.remove).toHaveBeenCalled();
});
it("noninterruptible bitmap completion after cancellation closes without transfer", async () => {
  let finish!: (v: ImageBitmap) => void;
  vi.stubGlobal(
    "createImageBitmap",
    vi.fn(
      () =>
        new Promise<ImageBitmap>((resolve) => {
          finish = resolve;
        }),
    ),
  );
  const controller = new AbortController(),
    pending = decodeMedia(request, controller.signal);
  await vi.waitFor(() => expect(createImageBitmap).toHaveBeenCalledTimes(1));
  expect(canvas.width).toBe(0);
  expect(canvas.height).toBe(0);
  controller.abort();
  finish(bitmap as unknown as ImageBitmap);
  await expect(pending).rejects.toMatchObject({ code: "MEDIA_CANCELLED" });
  expect(bitmap.close).toHaveBeenCalledTimes(1);
  expect(transfer).not.toHaveBeenCalled();
  expect(canvas.width).toBe(0);
});
it.each(["dimensions", "context", "transfer"])(
  "releases all owned resources on %s failure",
  async (mode) => {
    if (mode === "dimensions") bitmap.width = 99;
    if (mode === "context") canvas.getContext.mockReturnValue(null);
    if (mode === "transfer")
      transfer.mockImplementation(() => {
        throw new Error("transfer failed");
      });
    await expect(
      decodeMedia(request, new AbortController().signal),
    ).rejects.toThrow();
    expect(bitmap.close).toHaveBeenCalledTimes(1);
    expect(canvas.width).toBe(0);
    expect(canvas.height).toBe(0);
    expect(releaseLease).toHaveBeenCalledTimes(1);
  },
);
it("cancellation while reading blob skips starting an expensive decode", async () => {
  let finish!: (v: MediaLease) => void;
  vi.mocked(qualifiedMediaCache.acquire).mockImplementation(
    () =>
      new Promise<MediaLease>((resolve) => {
        finish = resolve;
      }),
  );
  const controller = new AbortController(),
    pending = decodeMedia(request, controller.signal);
  await vi.waitFor(() => expect(finish).toBeDefined());
  controller.abort();
  finish({
    blob: new Blob(["test"]),
    url: "blob:decoded-test",
    key: "lease",
    release: releaseLease,
  });
  await expect(pending).rejects.toMatchObject({ code: "MEDIA_CANCELLED" });
  expect(createImageBitmap).not.toHaveBeenCalled();
});

it("returns zero-backed canvas to its document pool and stale release cannot clear a new owner", async () => {
  const first = await decodeMedia(request, new AbortController().signal);
  first.release();
  expect(transfer).toHaveBeenLastCalledWith(null);
  expect(canvas.width).toBe(0);
  expect(canvas.height).toBe(0);
  const removalCount = canvas.remove.mock.calls.length;
  const second = await decodeMedia(
    {
      ...request,
      item: {
        ...request.item,
        asset_id: "other",
        file_id: "other",
        media_key: "other",
      },
    },
    new AbortController().signal,
  );
  expect(second.image).toBe(first.image);
  expect(document.createElement).toHaveBeenCalledTimes(1);
  expect(canvas.dataset.mediaOwner).toBe("other:preview");
  expect(canvas.width).toBe(20);
  expect(canvas.height).toBe(10);
  const transfers = transfer.mock.calls.length;
  first.release();
  expect(canvas.remove).toHaveBeenCalledTimes(removalCount);
  expect(transfer).toHaveBeenCalledTimes(transfers);
  expect(canvas.width).toBe(20);
  second.release();
  expect(transfer).toHaveBeenLastCalledWith(null);
  expect(canvas.width).toBe(0);
  expect(canvas.height).toBe(0);
});

it("three concurrent leases across many media identities reuse only three cleared canvases", async () => {
  const created: (typeof canvas)[] = [];
  vi.mocked(document.createElement).mockImplementation(() => {
    const current = {
      ...canvas,
      dataset: {},
      remove: vi.fn(),
      getContext: vi.fn(() => ({ transferFromImageBitmap: vi.fn() })),
    };
    created.push(current);
    return current as unknown as HTMLCanvasElement;
  });
  for (let cycle = 0; cycle < 10; cycle++) {
    const decoded = await Promise.all(
      [0, 1, 2].map((i) =>
        decodeMedia(
          {
            ...request,
            item: {
              ...request.item,
              asset_id: `${cycle}-${i}`,
              media_key: `${cycle}-${i}`,
            },
          },
          new AbortController().signal,
        ),
      ),
    );
    expect(new Set(decoded.map((r) => r.image)).size).toBe(3);
    for (const r of decoded) {
      r.release();
      r.release();
    }
    expect(created.every((c) => c.width === 0 && c.height === 0)).toBe(true);
  }
  expect(document.createElement).toHaveBeenCalledTimes(3);
  for (const c of created) expect(c.remove).toHaveBeenCalledTimes(10);
});

it("failed output-bitmap clearing still zeroes backing and returns a reusable canvas", async () => {
  const first = await decodeMedia(request, new AbortController().signal);
  transfer.mockImplementation((value) => {
    if (value === null) throw new Error("lost output context");
  });
  expect(() => first.release()).not.toThrow();
  expect(canvas.width).toBe(0);
  expect(canvas.height).toBe(0);
  expect(releaseLease).toHaveBeenCalledTimes(1);
  const second = await decodeMedia(request, new AbortController().signal);
  expect(second.image).toBe(first.image);
  expect(document.createElement).toHaveBeenCalledTimes(1);
  second.release();
});

it("GET/HEAD and decode can share two queue slots without nested acquisition deadlock", async () => {
  const { mediaQueue } = await import("../../shared/qualifiedMediaCache");
  vi.mocked(qualifiedMediaCache.acquire).mockImplementation(
    (_r, signal, priority) =>
      mediaQueue.run(signal, priority ?? 0, async () => ({
        blob: new Blob(["test"]),
        url: "blob:decoded-test",
        key: "lease",
        release: releaseLease,
      })),
  );
  const done = Promise.all([
    decodeMedia(request, new AbortController().signal, 0),
    decodeMedia(request, new AbortController().signal, 20),
  ]);
  const outcome = await Promise.race([
    done.then(() => "complete"),
    new Promise<string>((resolve) =>
      setTimeout(() => resolve("deadlock"), 200),
    ),
  ]);
  expect(outcome).toBe("complete");
  for (const resource of await done) resource.release();
  expect(mediaQueue.peak).toBeLessThanOrEqual(2);
  expect(releaseLease).toHaveBeenCalledTimes(2);
});
