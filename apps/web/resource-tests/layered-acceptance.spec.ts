import { configureObserver } from "./observer";
import { test, expect } from "@playwright/test";
import { readFileSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
const headers = { Authorization: "Bearer resource-test" };
test("Layered P4 fixed warm baseline and 1200 transitions", async ({
  page,
  browser,
}) => {
  test.setTimeout(1200000);
  const plan = JSON.parse(
    readFileSync("../../docs/reports/Layered-P4-Benchmark-Plan.json", "utf8"),
  );
  const paths = [
    "resource-tests/layered-acceptance.spec.ts",
    "resource-tests/observer.ts",
    "node_modules/playwright-core/package.json",
    "node_modules/playwright-core/lib/coreBundle.js",
    "src/features/library/ImageViewer.tsx",
    "src/features/library/MediaScheduler.ts",
    "src/features/library/compressedPrefetch.ts",
    "src/features/library/RenditionImage.tsx",
    "src/shared/qualifiedMediaCache.ts",
    "src/shared/api.ts",
    "../../scripts/browse_resource_server.py",
    "../../pvi_core/workflows/navigation.py",
    "../../docs/reports/Layered-P4-Benchmark-Plan.json",
    "dist/index.html",
  ];
  const sourceSha256 = Object.fromEntries(
    paths.map((p) => [
      p,
      createHash("sha256").update(readFileSync(p)).digest("hex"),
    ]),
  );
  const head = execFileSync("git", ["rev-parse", "HEAD"], {
    encoding: "utf8",
  }).trim();
  const observer = await configureObserver(page, "zero-body-retention");
  let navigationResponses = 0,
    lastNavigationResponseId = "";
  const observeNavigation = (event: {
    requestId: string;
    response: { url: string };
  }) => {
    if (new URL(event.response.url).pathname === "/api/browse/navigation") {
      navigationResponses++;
      lastNavigationResponseId = event.requestId;
    }
  };
  observer.primary.on("Network.responseReceived", observeNavigation);
  let observerBodyProof: { available: boolean; error?: string } | null = null;
  await page.addInitScript(() => {
    const urls = new Map<string, number>();
    let createdUrls = 0,
      revokedUrls = 0;
    let peakUrlBytes = 0,
      peakUrls = 0;
    const create = URL.createObjectURL.bind(URL),
      revoke = URL.revokeObjectURL.bind(URL);
    URL.createObjectURL = (blob) => {
      const url = create(blob);
      createdUrls++;
      urls.set(url, blob instanceof Blob ? blob.size : 0);
      peakUrls = Math.max(peakUrls, urls.size);
      peakUrlBytes = Math.max(
        peakUrlBytes,
        [...urls.values()].reduce((a, b) => a + b, 0),
      );
      return url;
    };
    URL.revokeObjectURL = (url) => {
      if (urls.delete(url)) revokedUrls++;
      revoke(url);
    };
    const bitmaps = new Set<ImageBitmap>();
    let pending = 0,
      created = 0,
      closed = 0,
      peak = 0;
    const decode = createImageBitmap.bind(window);
    window.createImageBitmap = (async (
      ...args: Parameters<typeof createImageBitmap>
    ) => {
      pending++;
      peak = Math.max(peak, pending + bitmaps.size);
      try {
        const bitmap = (await Reflect.apply(
          decode,
          window,
          args,
        )) as ImageBitmap;
        created++;
        bitmaps.add(bitmap);
        const close = bitmap.close.bind(bitmap);
        bitmap.close = () => {
          if (bitmaps.delete(bitmap)) closed++;
          close();
        };
        return bitmap;
      } finally {
        pending--;
      }
    }) as typeof createImageBitmap;
    let canvases: WeakRef<HTMLCanvasElement>[] = [];
    const element = document.createElement.bind(document);
    document.createElement = ((
      ...args: Parameters<typeof document.createElement>
    ) => {
      const node = Reflect.apply(element, document, args) as HTMLElement;
      if (node instanceof HTMLCanvasElement) canvases.push(new WeakRef(node));
      return node;
    }) as typeof document.createElement;
    Object.defineProperty(window, "__layeredResources", {
      get: () => {
        canvases = canvases.filter((r) => r.deref());
        return {
          urls: urls.size,
          createdUrls,
          revokedUrls,
          urlBytes: [...urls.values()].reduce((a, b) => a + b, 0),
          peakUrls,
          peakUrlBytes,
          pending,
          bitmapLive: bitmaps.size,
          created,
          closed,
          peak,
          canvasBackings: canvases.filter((r) => {
            const c = r.deref();
            return c && c.width > 0 && c.height > 0;
          }).length,
        };
      },
    });
  });
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch(),
      body = await response.json();
    if (body.features) {
      body.features.continuous_browse_v1.available = true;
      body.features.layered_browse_v1.available = true;
    }
    await route.fulfill({ response, json: body });
  });
  const facts = async () => {
    const r = await page.request.get("/api/__resource/facts", { headers });
    expect(r.ok()).toBeTruthy();
    return r.json();
  };
  const initialFacts = await facts(),
    system = await browser.newBrowserCDPSession(),
    cdp = await page.context().newCDPSession(page);
  await cdp.send("Performance.enable");
  async function rss() {
    const info = await system.send("SystemInfo.getProcessInfo");
    const r = await page.request.post("/api/__resource/rss", {
      headers,
      data: { pids: info.processInfo.map((p: { id: number }) => p.id) },
    });
    expect(r.ok()).toBeTruthy();
    const measured = await r.json();
    expect(measured.rss).toBeGreaterThan(0);
    return { ...measured, types: info.processInfo };
  }
  const native = () =>
    page.evaluate(() => Reflect.get(window, "__layeredResources"));
  const runtime = async () => ({
    dom: await cdp.send("Memory.getDOMCounters"),
    heap: await cdp.send("Performance.getMetrics"),
    native: await native(),
  });
  const metrics = () =>
    page.locator(".image-viewer").evaluate((el) =>
      Object.fromEntries(
        Object.entries((el as HTMLElement).dataset)
          .filter(([k]) => k.startsWith("media") || k.startsWith("cache"))
          .map(([k, v]) => [k, Number(v)]),
      ),
    );
  function checkMetrics(m: Record<string, number>) {
    for (const k of [
      "mediaObjects",
      "mediaBytes",
      "mediaOperations",
      "mediaPeakObjects",
      "mediaPeakBytes",
      "mediaPeakOperations",
      "cacheBytes",
      "cacheReservedBytes",
      "cacheEntries",
      "cacheReservedEntries",
      "cachePeakBytes",
      "cachePeakEntries",
      "mediaQueueActive",
      "mediaQueuePeak",
    ])
      expect(Number.isFinite(m[k]), `missing diagnostic ${k}`).toBeTruthy();
    expect(m.mediaPeakObjects).toBeLessThanOrEqual(3);
    expect(m.mediaPeakBytes).toBeLessThanOrEqual(plan.viewer_decoded_bytes);
    expect(m.mediaPeakOperations).toBeLessThanOrEqual(2);
    expect(m.cacheBytes + m.cacheReservedBytes).toBeLessThanOrEqual(
      plan.compressed_bytes,
    );
    expect(m.cacheEntries + m.cacheReservedEntries).toBeLessThanOrEqual(64);
    expect(m.cachePeakBytes).toBeLessThanOrEqual(plan.compressed_bytes);
    expect(m.cachePeakEntries).toBeLessThanOrEqual(64);
    expect(m.mediaQueuePeak).toBeLessThanOrEqual(2);
  }
  const coldBaseline = await rss(),
    observations: Record<string, any>[] = [],
    operations: Record<string, any>[] = [],
    warmups: Record<string, any>[] = [],
    runtimeSamples: Record<string, any>[] = [];
  let phase = "cold-list",
    sampling = true,
    samplingError: unknown = null,
    completed = 0,
    base400: Awaited<ReturnType<typeof rss>> | null = null,
    warmBaseline: Awaited<ReturnType<typeof rss>> | null = null,
    closed: Record<string, any> | null = null,
    sessionExit: Record<string, any> | null = null,
    error: unknown = null;
  const sampler = (async () => {
    while (sampling) {
      try {
        observations.push({ phase, completed, ...(await rss()) });
      } catch (e) {
        samplingError = e;
        break;
      }
      await new Promise((r) => setTimeout(r, 100));
    }
  })();
  const canvas = () => page.getByLabel("图片画布").locator("canvas");
  async function open(name: string) {
    await page.locator(".browse-card").filter({ hasText: name }).click();
    await expect(canvas()).toBeVisible();
  }
  async function back() {
    await page
      .getByRole("button", { name: "返回浏览结果", exact: true })
      .click();
    await expect(page.locator(".browse-card")).toHaveCount(21);
    await expect(page.locator(".image-viewer")).toHaveCount(0);
  }
  try {
    await page.request.post("/api/__resource/busy", {
      headers,
      data: { enabled: false },
    });
    const listStart = Date.now();
    await page.goto("/browse#token=resource-test");
    await expect(page.locator(".browse-card")).toHaveCount(21);
    await page.locator(".browse-card").first().scrollIntoViewIfNeeded();
    await expect(
      page.locator(".browse-card").first().locator("canvas"),
    ).toBeVisible();
    warmups.push({
      stage: "cold-list",
      ms: Date.now() - listStart,
      rss: await rss(),
    });
    phase = "cold-and-warmup-fixed-once";
    const start = Date.now();
    await open("image-03.jpg");
    await expect(canvas()).toHaveAttribute("data-media-owner", /:fit1600$/, {
      timeout: 30000,
    });
    warmups.push({
      stage: "fit1600-once",
      ms: Date.now() - start,
      rss: await rss(),
      runtime: await runtime(),
    });
    // Same image, explicit 100% display requests only fit2560, never the original.
    await page.getByLabel("图片画布").dblclick();
    await expect(canvas()).toHaveAttribute("data-media-owner", /:fit2560$/, {
      timeout: 60000,
    });
    warmups.push({
      stage: "fit2560-once",
      rss: await rss(),
      runtime: await runtime(),
    });
    const originalStart = Date.now();
    await page.getByRole("button", { name: "原尺寸", exact: true }).click();
    await expect(canvas()).toHaveAttribute("data-media-owner", /:original$/, {
      timeout: 30000,
    });
    expect(
      await canvas().evaluate((c) => [
        (c as HTMLCanvasElement).width,
        (c as HTMLCanvasElement).height,
      ]),
    ).toEqual([4096, 2048]);
    warmups.push({
      stage: "max-supported-original-once",
      ms: Date.now() - originalStart,
      rss: await rss(),
      runtime: await runtime(),
    });
    await back();
    await page.waitForTimeout(2000);
    warmBaseline = await rss();
    runtimeSamples.push({ stage: "fixed-warm-baseline", ...(await runtime()) });
    phase = "steady";
    await page.locator(".browse-card").first().click();
    await expect(canvas()).toBeVisible();
    let direction = "下一张";
    for (let i = 0; i < plan.operations; i++) {
      // Sweep every member, reverse at each end; after 400 also include bounded local reversals.
      if (i >= 400 && i % 40 >= 20)
        direction = i % 2 === 0 ? "上一张" : "下一张";
      let button = page.getByRole("button", { name: direction, exact: true });
      if (await button.isDisabled()) {
        direction = direction === "下一张" ? "上一张" : "下一张";
        button = page.getByRole("button", { name: direction, exact: true });
      }
      const previous = await canvas().getAttribute("alt"),
        began = Date.now();
      await button.click();
      await expect(canvas()).toBeVisible();
      await expect(canvas()).not.toHaveAttribute("alt", previous!);
      const firstPixelMs = Date.now() - began;
      // Allow the actual 150ms quality debounce to settle before the next operation.
      await page.waitForTimeout(180);
      await expect(canvas()).toBeVisible();
      const m = await metrics();
      checkMetrics(m);
      const n = await native();
      expect(n.pending + n.bitmapLive + n.canvasBackings).toBeLessThanOrEqual(
        3,
      );
      expect(n.urlBytes).toBeLessThanOrEqual(plan.compressed_bytes);
      expect(n.urls).toBeLessThanOrEqual(64);
      completed = i + 1;
      operations.push({
        index: completed,
        direction,
        firstPixelMs,
        metrics: m,
      });
      if (completed === 400) {
        base400 = await rss();
        runtimeSamples.push({ stage: "operation400", ...(await runtime()) });
      }
      if (completed % 100 === 0) {
        console.info(`P4 completed ${completed}/${plan.operations}`);
        runtimeSamples.push({
          stage: `operation${completed}`,
          rss: await rss(),
          ...(await runtime()),
        });
        writeFileSync(
          "../../docs/reports/Layered-P4-Resources.partial.json",
          JSON.stringify(
            {
              sourceSha256,
              plan,
              coldBaseline,
              warmups,
              warmBaseline,
              base400,
              completed,
              observations,
              runtimeSamples,
              validation: { status: "RUNNING_NOT_ACCEPTED" },
            },
            null,
            2,
          ),
        );
      }
    }
    expect(navigationResponses).toBeGreaterThanOrEqual(1202);
    expect(page.frames()).toHaveLength(1);
    expect(page.workers()).toHaveLength(0);
    expect(page.context().serviceWorkers()).toHaveLength(0);
    try {
      await observer.primary.send("Network.getResponseBody", {
        requestId: lastNavigationResponseId,
      });
      observerBodyProof = { available: true };
    } catch (e) {
      observerBodyProof = { available: false, error: String(e) };
    }
    expect(observerBodyProof.available).toBe(false);
    expect(observerBodyProof.error).toMatch(
      /evict|No data|No resource|not.*available/i,
    );
    phase = "close10s";
    await back();
    const closeImmediate = await rss();
    await page.waitForTimeout(10000);
    closed = {
      immediate: closeImmediate,
      after10s: await rss(),
      runtime: await runtime(),
    };
    // Gallery owns its own visible canvases. Logout must dispose gallery and clear compressed leases.
    phase = "session-exit";
    await page.evaluate(() => {
      location.hash = "token=invalid-layered-exit";
    });
    await expect(page.locator(".browse-card")).toHaveCount(0);
    await expect
      .poll(
        async () => {
          const n = await native();
          return n.urls + n.pending + n.bitmapLive + n.canvasBackings;
        },
        { timeout: 10000 },
      )
      .toBe(0);
    sessionExit = { rss: await rss(), runtime: await runtime() };
  } catch (e) {
    error = e;
  } finally {
    sampling = false;
    await sampler;
    observer.primary.off("Network.responseReceived", observeNavigation);
  }
  const last800 = observations.filter(
      (x) => x.phase === "steady" && x.completed >= 400,
    ),
    coldPeak =
      Math.max(coldBaseline.rss, ...observations.map((x) => x.rss)) -
      coldBaseline.rss;
  const tailGrowth =
    base400 && last800.length
      ? Math.max(...last800.map((x) => x.rss)) - base400.rss
      : null;
  const closeGrowth =
    closed && warmBaseline ? closed.after10s.rss - warmBaseline.rss : null;
  const p95 = operations.length
    ? [...operations.map((x) => x.firstPixelMs)].sort((a, b) => a - b)[
        Math.ceil(operations.length * 0.95) - 1
      ]
    : null;
  const changedSources = paths.filter(
    (p) =>
      sourceSha256[p] !==
      createHash("sha256").update(readFileSync(p)).digest("hex"),
  );
  const validation = {
    status:
      error || samplingError || changedSources.length
        ? "INCOMPLETE"
        : completed >= plan.operations &&
            p95 !== null &&
            p95 <= 3000 &&
            coldPeak <= plan.cold_peak_growth_bytes &&
            tailGrowth !== null &&
            tailGrowth <= plan.last800_growth_bytes &&
            closeGrowth !== null &&
            closeGrowth <= plan.close10s_growth_bytes
          ? "PASS_RESOURCE_SCOPE"
          : "FAIL_RESOURCE_GATE",
    sourceUnchanged: changedSources.length === 0,
    changedSources,
    coldPeak,
    tailGrowth,
    closeGrowth,
    p95,
    completed,
    forced_gc: false,
    capabilities_enabled_in_product: false,
    error: error ? String(error) : null,
    samplingError: samplingError ? String(samplingError) : null,
  };
  writeFileSync(
    "../../docs/reports/Layered-P4-Resources.json",
    JSON.stringify(
      {
        head,
        sourceSha256,
        observer: {
          ...observer.evidence,
          navigationResponses,
          bodyProof: observerBodyProof,
          playwrightVersion: JSON.parse(
            readFileSync("node_modules/playwright-core/package.json", "utf8"),
          ).version,
        },
        plan,
        browser: browser.version(),
        initialFacts,
        endFacts: await facts().catch((e) => ({ unavailable: String(e) })),
        coldBaseline,
        warmups,
        warmBaseline,
        base400,
        operations,
        observations,
        runtimeSamples,
        closed,
        sessionExit,
        validation,
        scope:
          "One fixed warmup; fresh browser process, OS cache not cleared; dynamic CDP processes including GPU/network; sampled RSS, not instantaneous peak; catalog resource run only. Metadata and other-entry functional evidence remain separate.",
      },
      null,
      2,
    ),
  );
  expect(changedSources).toEqual([]);
  expect(error).toBeNull();
  expect(samplingError).toBeNull();
  expect(completed).toBeGreaterThanOrEqual(1200);
  expect(coldPeak).toBeLessThanOrEqual(plan.cold_peak_growth_bytes);
  expect(tailGrowth).not.toBeNull();
  expect(tailGrowth!).toBeLessThanOrEqual(plan.last800_growth_bytes);
  expect(closeGrowth!).toBeLessThanOrEqual(plan.close10s_growth_bytes);
  expect(p95!).toBeLessThanOrEqual(3000);
});
