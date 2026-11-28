import { afterEach, expect, it, vi } from "vitest";
import { QualifiedMediaCache, mediaQueue } from "./qualifiedMediaCache";
import type { MediaRequest } from "../features/library/mediaTypes";
const req = (id = "a", size = 4): MediaRequest => ({
  variant: "preview",
  item: {
    asset_id: id,
    file_id: id,
    media_ticket: id,
    media_key: id,
    width: 2,
    height: 2,
    format: "PNG",
    display_name: id,
    preview: {
      available: true,
      width: 2,
      height: 2,
      format: "PNG",
      limited: true,
      byte_size: size,
    },
  },
});
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
afterEach(() => vi.restoreAllMocks());
it("coalesced GET followers must qualify their own ticket", async () => {
  let finish!: (b: Blob) => void;
  const verify = vi.fn(async (r: MediaRequest) => {
    if (r.item.media_ticket === "expired") throw new Error("expired grant");
  });
  const cache = new QualifiedMediaCache(
    16,
    4,
    () =>
      new Promise<Blob>((r) => {
        finish = r;
      }),
    verify,
  );
  const good = cache.acquire(req(), new AbortController().signal);
  const bad = cache
    .acquire(
      { ...req(), item: { ...req().item, media_ticket: "expired" } },
      new AbortController().signal,
    )
    .catch((e) => e.message);
  await tick();
  finish(new Blob(["1234"]));
  const first = await good;
  expect(await bad).toBe("expired grant");
  first.release();
  cache.clear();
});
it("clear keeps pinned retired blob bytes charged until the consumer releases", async () => {
  const cache = new QualifiedMediaCache(
    4,
    1,
    async () => new Blob(["1234"]),
    async () => {},
  );
  const lease = await cache.acquire(req(), new AbortController().signal);
  await tick();
  cache.clear();
  expect(cache.stats().bytes).toBe(4);
  await expect(
    cache.acquire(req("b"), new AbortController().signal),
  ).rejects.toMatchObject({ code: "MEDIA_CACHE_BUSY" });
  lease.release();
  expect(cache.stats().bytes).toBe(0);
  cache.clear();
});
it("session-invalidated pinned entry and its replacement both count toward compressed bytes", async () => {
  const cache = new QualifiedMediaCache(
    8,
    2,
    async () => new Blob(["1234"]),
    async () => {},
  );
  const first = await cache.acquire(req(), new AbortController().signal);
  await tick();
  cache.clear();
  const second = await cache.acquire(req(), new AbortController().signal);
  await tick();
  expect(cache.stats().bytes).toBe(8);
  first.release();
  expect(cache.stats().bytes).toBe(4);
  second.release();
  cache.clear();
});

it("LRU honors hits within the same millisecond and revokes only evicted URLs", async () => {
  vi.spyOn(Date, "now").mockReturnValue(1);
  const revoke = vi.spyOn(URL, "revokeObjectURL");
  const fetch = vi.fn(async () => new Blob(["1234"])),
    verify = vi.fn(async () => {});
  const cache = new QualifiedMediaCache(8, 2, fetch, verify);
  const a = await cache.acquire(req("a"), new AbortController().signal);
  a.release();
  await tick();
  const b = await cache.acquire(req("b"), new AbortController().signal);
  b.release();
  await tick();
  const again = await cache.acquire(req("a"), new AbortController().signal);
  again.release();
  const c = await cache.acquire(req("c"), new AbortController().signal);
  c.release();
  await tick();
  expect(revoke).toHaveBeenCalledWith(b.url);
  expect(revoke).not.toHaveBeenCalledWith(a.url);
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(verify).toHaveBeenCalledTimes(1);
  cache.clear();
  expect(revoke.mock.calls.filter(([url]) => url === a.url)).toHaveLength(1);
  expect(cache.stats().bytes).toBe(0);
  expect(cache.stats().peakEntries).toBe(2);
});
it("all pending and retired downloads retain reservations across epoch clear", async () => {
  const pending: ((blob: Blob) => void)[] = [];
  const create = vi.spyOn(URL, "createObjectURL");
  const cache = new QualifiedMediaCache(
    8,
    2,
    () => new Promise<Blob>((resolve) => pending.push(resolve)),
    async () => {},
  );
  const a = cache
    .acquire(req("a"), new AbortController().signal)
    .catch((e) => e.code);
  const b = cache
    .acquire(req("b"), new AbortController().signal)
    .catch((e) => e.code);
  await tick();
  expect(cache.stats().reserved).toBe(8);
  expect(cache.stats().reservedEntries).toBe(2);
  cache.clear();
  await expect(
    cache.acquire(req("c"), new AbortController().signal),
  ).rejects.toMatchObject({ code: "MEDIA_CACHE_BUSY" });
  pending.forEach((resolve) => resolve(new Blob(["1234"])));
  expect(await a).toBe("MEDIA_CANCELLED");
  expect(await b).toBe("MEDIA_CANCELLED");
  await tick();
  expect(create).not.toHaveBeenCalled();
  expect(cache.stats().reserved).toBe(0);
  expect(cache.stats().reservedEntries).toBe(0);
});
it("one coalesced consumer cancel does not abort another but its follower still verifies", async () => {
  let finish!: (blob: Blob) => void, network!: AbortSignal;
  const fetch = vi.fn((_r: MediaRequest, signal: AbortSignal) => {
    network = signal;
    return new Promise<Blob>((resolve) => {
      finish = resolve;
    });
  });
  const verify = vi.fn(async () => {}),
    cache = new QualifiedMediaCache(8, 2, fetch, verify);
  const abort = new AbortController();
  const a = cache.acquire(req(), abort.signal).catch((e) => e.code);
  const b = cache.acquire(req(), new AbortController().signal);
  await tick();
  abort.abort();
  expect(await a).toBe("MEDIA_CANCELLED");
  expect(network.aborted).toBe(false);
  finish(new Blob(["1234"]));
  const lease = await b;
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(verify).toHaveBeenCalledTimes(1);
  lease.release();
  await tick();
  cache.clear();
});
it("cache hits cannot bypass a failed HEAD grant or leak verification pins", async () => {
  const fetch = vi.fn(async () => new Blob(["1234"])),
    verify = vi.fn(async () => {
      throw new Error("hidden");
    });
  const cache = new QualifiedMediaCache(4, 1, fetch, verify);
  const lease = await cache.acquire(req(), new AbortController().signal);
  lease.release();
  await tick();
  await expect(
    cache.acquire(req(), new AbortController().signal),
  ).rejects.toThrow("hidden");
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(verify).toHaveBeenCalledTimes(1);
  const other = await cache.acquire(req("b"), new AbortController().signal);
  other.release();
  await tick();
  cache.clear();
  expect(cache.stats().bytes).toBe(0);
});
it("declared length mismatch creates no cached URL and returns reservation", async () => {
  const create = vi.spyOn(URL, "createObjectURL");
  const cache = new QualifiedMediaCache(
    8,
    2,
    async () => new Blob(["12345"]),
    async () => {},
  );
  await expect(
    cache.acquire(req(), new AbortController().signal),
  ).rejects.toMatchObject({ code: "MEDIA_DESCRIPTION_INVALID" });
  expect(create).not.toHaveBeenCalled();
  expect(cache.stats().reserved).toBe(0);
  expect(cache.stats().entries).toBe(0);
});

it("queue handles synchronous failures, cancellation and current/grid/prefetch priorities", async () => {
  const { MediaQueue } = await import("./qualifiedMediaCache");
  const queue = new MediaQueue();
  let finish1!: () => void, finish2!: () => void;
  const first = queue.run(
    new AbortController().signal,
    10,
    () =>
      new Promise<void>((r) => {
        finish1 = r;
      }),
  );
  const second = queue.run(
    new AbortController().signal,
    10,
    () =>
      new Promise<void>((r) => {
        finish2 = r;
      }),
  );
  await tick();
  const order: string[] = [];
  const aborted = new AbortController();
  const removed = queue
    .run(aborted.signal, 0, async () => {
      order.push("cancelled");
    })
    .catch((e) => e.code);
  aborted.abort();
  const prefetch = queue.run(new AbortController().signal, 20, async () => {
    order.push("prefetch");
  });
  const grid = queue.run(new AbortController().signal, 10, async () => {
    order.push("grid");
  });
  const current = queue.run(new AbortController().signal, 0, async () => {
    order.push("current");
  });
  finish1();
  finish2();
  await Promise.all([first, second, prefetch, grid, current]);
  expect(await removed).toBe("MEDIA_CANCELLED");
  expect(order).toEqual(["current", "grid", "prefetch"]);
  await expect(
    queue.run(new AbortController().signal, 0, () => {
      throw new Error("sync");
    }),
  ).rejects.toThrow("sync");
  await tick();
  expect(queue.active).toBe(0);
  expect(queue.peak).toBe(2);
});

it("immutable Blob reuse survives wall-clock age but still checks each renewed or expired ticket", async () => {
  let now = 100;
  vi.spyOn(Date, "now").mockImplementation(() => now);
  const fetch = vi.fn(async () => new Blob(["1234"]));
  const verify = vi.fn(async (r: MediaRequest) => {
    if (r.item.media_ticket === "expired") throw new Error("expired grant");
  });
  const cache = new QualifiedMediaCache(8, 2, fetch, verify);
  const first = await cache.acquire(req(), new AbortController().signal);
  first.release();
  await tick();
  now += 300001;
  const renewed = await cache.acquire(
    { ...req(), item: { ...req().item, media_ticket: "renewed" } },
    new AbortController().signal,
  );
  expect(renewed.blob).toBe(first.blob);
  expect(renewed.url).toBe(first.url);
  renewed.release();
  now += 365 * 24 * 60 * 60 * 1000;
  await expect(
    cache.acquire(
      { ...req(), item: { ...req().item, media_ticket: "expired" } },
      new AbortController().signal,
    ),
  ).rejects.toThrow("expired grant");
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(verify).toHaveBeenCalledTimes(2);
  expect(cache.stats()).toMatchObject({
    hits: 1,
    misses: 1,
    singleFlightHits: 0,
    blobCreations: 1,
  });
  cache.clear();
  expect(cache.stats().bytes).toBe(0);
});

it("lifetime diagnostics distinguish published blobs, cache hits and coalesced hits across clear", async () => {
  let finish!: (blob: Blob) => void;
  const fetch = vi.fn(
    () =>
      new Promise<Blob>((resolve) => {
        finish = resolve;
      }),
  );
  const verify = vi.fn(async () => {}),
    cache = new QualifiedMediaCache(8, 2, fetch, verify);
  const first = cache.acquire(req(), new AbortController().signal);
  const follower = cache.acquire(req(), new AbortController().signal);
  await tick();
  expect(cache.stats()).toMatchObject({ misses: 1, blobCreations: 0, hits: 0 });
  finish(new Blob(["1234"]));
  const leases = await Promise.all([first, follower]);
  leases.forEach((lease) => lease.release());
  await tick();
  const cached = await cache.acquire(req(), new AbortController().signal);
  cached.release();
  expect(cache.stats()).toMatchObject({
    misses: 1,
    blobCreations: 1,
    hits: 2,
    singleFlightHits: 1,
  });
  expect(verify).toHaveBeenCalledTimes(2);
  cache.clear();
  expect(cache.stats()).toMatchObject({
    bytes: 0,
    entries: 0,
    misses: 1,
    blobCreations: 1,
    hits: 2,
    singleFlightHits: 1,
  });
  const fresh = cache.acquire(req(), new AbortController().signal);
  await tick();
  finish(new Blob(["1234"]));
  const lease = await fresh;
  lease.release();
  await tick();
  expect(cache.stats()).toMatchObject({
    misses: 2,
    blobCreations: 2,
    hits: 2,
    singleFlightHits: 1,
  });
  cache.clear();
});

it("prefetch residency returns no bytes or grant, skips HEAD, and actual display still rejects stale qualification", async () => {
  const fetch = vi.fn(async () => new Blob(["1234"]));
  const verify = vi.fn(async (r: MediaRequest) => {
    if (r.item.media_ticket === "expired") throw new Error("expired grant");
  });
  const revoke = vi.spyOn(URL, "revokeObjectURL"),
    cache = new QualifiedMediaCache(8, 2, fetch, verify);
  await expect(
    cache.prefetch(req(), new AbortController().signal),
  ).resolves.toBeUndefined();
  await tick();
  const expired = {
    ...req(),
    item: { ...req().item, media_ticket: "expired" },
  };
  await expect(
    cache.prefetch(expired, new AbortController().signal),
  ).resolves.toBeUndefined();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(verify).not.toHaveBeenCalled();
  expect(cache.stats()).toMatchObject({
    prefetchHits: 1,
    hits: 0,
    misses: 1,
    blobCreations: 1,
  });
  await expect(
    cache.acquire(expired, new AbortController().signal),
  ).rejects.toThrow("expired grant");
  const shown = await cache.acquire(req(), new AbortController().signal);
  shown.release();
  expect(verify).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenCalledTimes(1);
  cache.clear();
  expect(cache.stats().bytes).toBe(0);
  expect(revoke).toHaveBeenCalledTimes(1);
  await cache.prefetch(req(), new AbortController().signal);
  await tick();
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(cache.stats()).toMatchObject({
    misses: 2,
    blobCreations: 2,
    prefetchHits: 1,
  });
  cache.clear();
  expect(revoke).toHaveBeenCalledTimes(2);
});

it("cancelled missing prefetch keeps its in-flight reservation until settlement and never publishes stale bytes", async () => {
  let finish!: (blob: Blob) => void, network!: AbortSignal;
  const fetch = vi.fn((_r: MediaRequest, signal: AbortSignal) => {
    network = signal;
    return new Promise<Blob>((resolve) => {
      finish = resolve;
    });
  });
  const cache = new QualifiedMediaCache(4, 1, fetch, async () => {}),
    controller = new AbortController();
  const pending = cache.prefetch(req(), controller.signal).catch((e) => e.code);
  await tick();
  controller.abort();
  expect(await pending).toBe("MEDIA_CANCELLED");
  expect(network.aborted).toBe(true);
  cache.clear();
  expect(cache.stats().reserved).toBe(4);
  await expect(
    cache.prefetch(req("new"), new AbortController().signal),
  ).rejects.toMatchObject({ code: "MEDIA_CACHE_BUSY" });
  finish(new Blob(["1234"]));
  await tick();
  expect(cache.stats()).toMatchObject({
    reserved: 0,
    reservedEntries: 0,
    entries: 0,
    bytes: 0,
    blobCreations: 0,
  });
});

it("a missing prefetch GET cannot authorize a coalesced display with a different expired ticket", async () => {
  let finish!: (blob: Blob) => void;
  const verify = vi.fn(async () => {
    throw new Error("expired display grant");
  });
  const cache = new QualifiedMediaCache(
    8,
    2,
    () =>
      new Promise<Blob>((resolve) => {
        finish = resolve;
      }),
    verify,
  );
  const warm = cache.prefetch(req(), new AbortController().signal);
  const shown = cache
    .acquire(
      { ...req(), item: { ...req().item, media_ticket: "expired" } },
      new AbortController().signal,
    )
    .catch((e) => e.message);
  await tick();
  finish(new Blob(["1234"]));
  await warm;
  expect(await shown).toBe("expired display grant");
  expect(verify).toHaveBeenCalledTimes(1);
  await tick();
  cache.clear();
  expect(cache.stats().bytes).toBe(0);
});
