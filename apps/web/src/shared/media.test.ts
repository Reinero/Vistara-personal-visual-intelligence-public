import { afterEach, expect, it, vi } from "vitest";
import {
  imageBlob,
  setToken,
  getSessionRevision,
  subscribeSessionRevision,
} from "./api";
const expected = {
  asset_id: "a",
  file_id: "f",
  variant: "original",
  width: 60,
  height: 80,
  format: "JPEG",
};
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});
function response(metadata: object | null, status = 200, error?: string) {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          error ? JSON.stringify({ error: { code: error } }) : "image",
          {
            status,
            headers: metadata
              ? { "X-PVI-Media": JSON.stringify(metadata) }
              : {},
          },
        ),
    ),
  );
}
it("original EXIF raw dimensions may transpose display dimensions", async () => {
  response({ ...expected, width: 80, height: 60 });
  const url = await imageBlob(
    "/qualified",
    new AbortController().signal,
    expected,
  );
  URL.revokeObjectURL(url);
});
it("preview dimensions and identities remain exact", async () => {
  const preview = { ...expected, variant: "preview" };
  response({ ...preview, width: 80, height: 60 });
  await expect(
    imageBlob("/qualified", new AbortController().signal, preview),
  ).rejects.toMatchObject({ code: "MEDIA_DESCRIPTION_INVALID" });
  response({ ...expected, file_id: "other" });
  await expect(
    imageBlob("/qualified", new AbortController().signal, expected),
  ).rejects.toMatchObject({ code: "MEDIA_DESCRIPTION_INVALID" });
});
it("budget rejection preserves its actionable code and creates no blob", async () => {
  response(null, 409, "MEDIA_RESOURCE_LIMIT");
  const create = vi.spyOn(URL, "createObjectURL");
  await expect(
    imageBlob("/qualified", new AbortController().signal, expected),
  ).rejects.toMatchObject({ code: "MEDIA_RESOURCE_LIMIT", status: 409 });
  expect(create).not.toHaveBeenCalled();
  expect(fetch).toHaveBeenCalledTimes(1);
});
it("session observers see new revision only on change and may unsubscribe", () => {
  setToken("before-media-review");
  const seen: number[] = [];
  const off = subscribeSessionRevision(() => seen.push(getSessionRevision()));
  const before = getSessionRevision();
  setToken("after-media-review");
  setToken("after-media-review");
  off();
  setToken("end-media-review");
  expect(seen).toEqual([before + 1]);
});

it("stream enforces actual bytes even when content-length understates the body", async () => {
  const { mediaBlob } = await import("./api");
  const cancel = vi.fn();
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      c.enqueue(new Uint8Array([1, 2, 3]));
      c.enqueue(new Uint8Array([4, 5, 6]));
    },
    cancel,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () => new Response(stream, { headers: { "Content-Length": "2" } }),
    ),
  );
  await expect(
    mediaBlob("/qualified", new AbortController().signal, undefined, 4),
  ).rejects.toMatchObject({ code: "MEDIA_RESOURCE_LIMIT" });
  expect(cancel).toHaveBeenCalledTimes(1);
});
it("aborting a stalled body cancels its reader and does not wait for more chunks", async () => {
  const { mediaBlob } = await import("./api");
  const cancel = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          new ReadableStream<Uint8Array>({
            start(c) {
              c.enqueue(new Uint8Array([1]));
            },
            cancel,
          }),
        ),
    ),
  );
  const controller = new AbortController();
  const read = mediaBlob("/qualified", controller.signal, undefined, 4);
  await new Promise((resolve) => setTimeout(resolve, 0));
  controller.abort();
  await expect(read).rejects.toMatchObject({ code: "MEDIA_CANCELLED" });
  expect(cancel).toHaveBeenCalledTimes(1);
});
it("invalid byte limits fail before network and exact stream boundaries succeed", async () => {
  const { mediaBlob } = await import("./api");
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(new Uint8Array([1, 2, 3, 4]))),
  );
  await expect(
    mediaBlob(
      "/qualified",
      new AbortController().signal,
      undefined,
      Number.NaN,
    ),
  ).rejects.toMatchObject({ code: "MEDIA_RESOURCE_LIMIT" });
  expect(fetch).not.toHaveBeenCalled();
  const result = await mediaBlob(
    "/qualified",
    new AbortController().signal,
    undefined,
    4,
  );
  expect(result.size).toBe(4);
});
