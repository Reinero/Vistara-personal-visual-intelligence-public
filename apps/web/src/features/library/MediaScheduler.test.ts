import { expect, it, vi } from "vitest";
import {
  MediaScheduler,
  type DecodedMedia,
  type MediaRequest,
} from "./MediaScheduler";
import type { NavigationItem } from "./useBrowseNavigation";
const item = (id: string, pixels = 10): NavigationItem => ({
  asset_id: id,
  file_id: id,
  media_key: id,
  media_ticket: id,
  width: pixels,
  height: 1,
  format: "PNG",
  display_name: id,
  preview: {
    available: true,
    width: pixels,
    height: 1,
    format: "PNG",
    limited: true,
  },
});
const resource = (): DecodedMedia => ({
  image: {} as HTMLImageElement,
  url: "blob:fake",
  release: vi.fn(),
});
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
it("reuses neighboring decode only after new qualification and disposes all objects", async () => {
  const load = vi.fn(async () => resource()),
    verify = vi.fn(async () => {});
  const pool = new MediaScheduler(load, 120, verify);
  const a = item("a"),
    b = item("b"),
    c = item("c");
  await pool.window({ item: a, variant: "preview" }, [b, c]);
  await tick();
  expect(pool.stats().objects).toBe(3);
  expect(pool.stats().bytes).toBe(120);
  await pool.window({ item: b, variant: "preview" }, [a, c]);
  expect(load).toHaveBeenCalledTimes(3);
  expect(verify).toHaveBeenCalledTimes(1);
  pool.clear();
  expect(pool.stats().objects).toBe(0);
  for (const r of load.mock.results)
    expect((await r.value).release).toHaveBeenCalledTimes(1);
});
it("retiring noninterruptible decodes keep reservations across a new window", async () => {
  const pending: {
    r: MediaRequest;
    resolve: (r: DecodedMedia) => void;
    signal: AbortSignal;
  }[] = [];
  const load = vi.fn(
    (r: MediaRequest, signal: AbortSignal) =>
      new Promise<DecodedMedia>((resolve) =>
        pending.push({ r, signal, resolve }),
      ),
  );
  const pool = new MediaScheduler(load, 120, async () => {});
  const first = pool
    .window({ item: item("a"), variant: "preview" }, [item("b"), item("c")])
    .catch((e) => e.code);
  expect(pending.length).toBe(2);
  pool.clear();
  const second = pool.window(
    { item: item("d"), variant: "preview" },
    [],
    false,
  );
  expect(pool.stats().operations).toBe(2);
  expect(pending.length).toBe(2);
  const old = resource();
  pending[0].resolve(old);
  await tick();
  expect(old.release).toHaveBeenCalledTimes(1);
  expect(pending.length).toBe(3);
  pending[1].resolve(resource());
  pending[2].resolve(resource());
  await second;
  expect(await first).toBe("MEDIA_CANCELLED");
  expect(pool.stats().peakObjects).toBeLessThanOrEqual(3);
  expect(pool.stats().peakBytes).toBeLessThanOrEqual(120);
  expect(pool.stats().peakOperations).toBe(2);
  pool.dispose();
});
it("rejects oversized current before download and prioritizes current by evicting neighbors", async () => {
  const load = vi.fn(async () => resource()),
    pool = new MediaScheduler(load, 120, async () => {});
  await expect(
    pool.window({ item: item("large", 31), variant: "original" }, []),
  ).rejects.toMatchObject({ code: "MEDIA_RESOURCE_LIMIT" });
  expect(load).not.toHaveBeenCalled();
  await pool.window({ item: item("a"), variant: "preview" }, [
    item("b"),
    item("c"),
  ]);
  await tick();
  await pool.window({ item: item("original", 30), variant: "original" }, []);
  expect(pool.stats().bytes).toBe(120);
  expect(pool.stats().objects).toBe(1);
  pool.dispose();
});
it("does not retry failed prefetch forever or surface it as current success", async () => {
  const load = vi.fn(async (r: MediaRequest) => {
    if (r.item.asset_id === "b") throw new Error("offline");
    return resource();
  });
  const pool = new MediaScheduler(load, 120, async () => {});
  await pool.window({ item: item("a"), variant: "preview" }, [item("b")]);
  await tick();
  expect(load).toHaveBeenCalledTimes(2);
  await expect(
    pool.window({ item: item("b"), variant: "preview" }, [], false),
  ).rejects.toThrow("offline");
  pool.dispose();
});
it("failed requalification removes cached image instead of showing it", async () => {
  const pool = new MediaScheduler(
    async () => resource(),
    120,
    async () => {
      throw new Error("stale");
    },
  );
  await pool.window({ item: item("a"), variant: "preview" }, []);
  await expect(
    pool.window({ item: item("a"), variant: "preview" }, []),
  ).rejects.toThrow("stale");
  expect(pool.stats().objects).toBe(0);
  pool.dispose();
});

it("an aborted old qualification cannot retire the same cached image owned by a newer window", async () => {
  const checks: {
    resolve: () => void;
    reject: (e: unknown) => void;
    signal: AbortSignal;
  }[] = [];
  const decoded = resource();
  const pool = new MediaScheduler(
    async () => decoded,
    120,
    (_r, signal) =>
      new Promise<void>((resolve, reject) =>
        checks.push({ resolve, reject, signal }),
      ),
  );
  const current = { item: item("a"), variant: "preview" as const };
  await pool.window(current, []);
  const old = pool.window(current, []).catch((e) => e.code);
  await tick();
  const latest = pool.window(current, []);
  await tick();
  expect(checks[0].signal.aborted).toBe(true);
  checks[0].reject(new Error("old aborted check"));
  await tick();
  expect(decoded.release).not.toHaveBeenCalled();
  checks[1].resolve();
  expect(await latest).toBe(decoded);
  expect(await old).toBe("MEDIA_CANCELLED");
  pool.dispose();
});

it("cached current qualification runs before starting new neighbor downloads", async () => {
  const load = vi.fn(async () => resource());
  let release!: () => void;
  const verify = vi.fn(
    () =>
      new Promise<void>((resolve) => {
        release = resolve;
      }),
  );
  const pool = new MediaScheduler(load, 120, verify);
  const current = { item: item("a"), variant: "preview" as const };
  await pool.window(current, []);
  const next = pool.window(current, [item("b"), item("c")]);
  await tick();
  expect(verify).toHaveBeenCalledTimes(1);
  expect(load).toHaveBeenCalledTimes(1);
  release();
  await next;
  await tick();
  expect(load).toHaveBeenCalledTimes(3);
  expect(pool.stats().peakOperations).toBeLessThanOrEqual(2);
  pool.dispose();
});

it("clearing a full retiring pool cancels its waiter then permits a fresh window", async () => {
  const pending: ((r: DecodedMedia) => void)[] = [];
  const pool = new MediaScheduler(
    () => new Promise<DecodedMedia>((resolve) => pending.push(resolve)),
    80,
    async () => {},
  );
  const old = pool
    .window({ item: item("a"), variant: "preview" }, [item("b")])
    .catch((e) => e.code);
  const waiting = pool
    .window({ item: item("c"), variant: "preview" }, [])
    .catch((e) => e.code);
  pool.clear();
  expect(await waiting).toBe("MEDIA_CANCELLED");
  pending[0](resource());
  pending[1](resource());
  await tick();
  expect(await old).toBe("MEDIA_CANCELLED");
  expect(pool.stats().objects).toBe(0);
  expect(pool.stats().operations).toBe(0);
  const fresh = pool.window({ item: item("d"), variant: "preview" }, []);
  pending[2](resource());
  await fresh;
  pool.dispose();
  expect(pool.stats().objects).toBe(0);
});

it("cached current can preempt an abortable neighbor instead of waiting behind two downloads", async () => {
  const aborted: string[] = [];
  const load = vi.fn((request: MediaRequest, signal: AbortSignal) =>
    request.item.asset_id === "a"
      ? Promise.resolve(resource())
      : new Promise<DecodedMedia>((_resolve, reject) =>
          signal.addEventListener(
            "abort",
            () => {
              aborted.push(request.item.asset_id);
              reject(new Error("aborted"));
            },
            { once: true },
          ),
        ),
  );
  const verify = vi.fn(async () => {});
  const pool = new MediaScheduler(load, 120, verify);
  const current = { item: item("a"), variant: "preview" as const };
  await pool.window(current, [item("b"), item("c")]);
  await tick();
  expect(pool.stats().operations).toBe(2);
  await pool.window(current, [item("b"), item("c")]);
  expect(aborted).toContain("c");
  expect(verify).toHaveBeenCalledTimes(1);
  expect(pool.stats().peakOperations).toBeLessThanOrEqual(2);
  pool.dispose();
  await tick();
  expect(pool.stats().objects).toBe(0);
});

it("successful progressive replacement releases temporary lower pixels and restores both neighbors", async () => {
  const low = resource(),
    high = resource();
  let finish!: (value: DecodedMedia) => void;
  const load = vi.fn((r: MediaRequest) =>
    r.variant === "fit1600"
      ? new Promise<DecodedMedia>((resolve) => {
          finish = resolve;
        })
      : Promise.resolve(r.item.asset_id === "a" ? low : resource()),
  );
  const pool = new MediaScheduler(load, 200, async () => {});
  const a = {
    ...item("a"),
    renditions: {
      fit1600: {
        state: "READY" as const,
        recipe_id: "fit1600",
        recipe_key: "recipe",
        width: 20,
        height: 1,
        format: "PNG",
      },
    },
  };
  const preview: MediaRequest = { item: a, variant: "preview" };
  await pool.window(preview, [], false);
  const upgrade = pool.window(
    { item: a, variant: "fit1600" },
    [item("b"), item("c")],
    true,
    preview,
  );
  await tick();
  expect(low.release).not.toHaveBeenCalled();
  finish(high);
  expect(await upgrade).toBe(high);
  await tick();
  expect(low.release).toHaveBeenCalledTimes(1);
  expect(
    load.mock.calls.map(([r]) => `${r.item.asset_id}:${r.variant}`),
  ).toContain("c:preview");
  expect(pool.stats().objects).toBe(3);
  expect(pool.stats().peakObjects).toBeLessThanOrEqual(3);
  expect(pool.stats().peakBytes).toBeLessThanOrEqual(200);
  pool.dispose();
});

it("failed progressive upgrade retains the lower rendition until explicit clear", async () => {
  const low = resource();
  const pool = new MediaScheduler(
    async (r: MediaRequest) => {
      if (r.variant === "fit1600") throw new Error("upgrade failed");
      return low;
    },
    200,
    async () => {},
  );
  const a = {
    ...item("a"),
    renditions: {
      fit1600: {
        state: "READY" as const,
        recipe_id: "fit1600",
        recipe_key: "recipe",
        width: 20,
        height: 1,
        format: "PNG",
      },
    },
  };
  const preview: MediaRequest = { item: a, variant: "preview" };
  await pool.window(preview, [], false);
  await expect(
    pool.window({ item: a, variant: "fit1600" }, [], false, preview),
  ).rejects.toThrow("upgrade failed");
  expect(low.release).not.toHaveBeenCalled();
  expect(pool.stats().objects).toBe(1);
  pool.clear();
  expect(low.release).toHaveBeenCalledTimes(1);
});
