import { test, expect } from "@playwright/test";
import { writeFileSync, readFileSync } from "node:fs";
import { createHash } from "node:crypto";
const headers = { Authorization: "Bearer resource-test" };
test("B3c frozen decode, cancellation and RSS matrix", async ({
  page,
  browser,
}) => {
  const evidencePaths = ["src/features/library/MediaScheduler.ts", "src/features/library/ImageViewer.tsx", "src/features/library/BrowsePage.tsx", "src/features/library/AssetDetail.tsx", "src/shared/api.ts", "resource-tests/decode.spec.ts", "../../scripts/browse_resource_server.py", "../../pvi_core/workflows/navigation.py", "../../services/api/navigation.py", "../../docs/reports/M1-B3c-Benchmark-Plan.json", "dist/index.html"];
  const sourceSha256 = Object.fromEntries(evidencePaths.map(path=>[path,createHash("sha256").update(readFileSync(path)).digest("hex")]));
  const plan = JSON.parse(
    readFileSync("../../docs/reports/M1-B3c-Benchmark-Plan.json", "utf8"),
  );
  await page.addInitScript(() => {
    const urls = new Set<string>();
    const create = URL.createObjectURL.bind(URL),
      revoke = URL.revokeObjectURL.bind(URL);
    URL.createObjectURL = (blob) => {
      const url = create(blob);
      urls.add(url);
      return url;
    };
    URL.revokeObjectURL = (url) => {
      urls.delete(url);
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
    Object.defineProperty(window, "__b3cResources", {
      get: () => {
        canvases = canvases.filter((r) => r.deref());
        return {
          urls: urls.size,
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
      data = await response.json();
    if (data.features) data.features.continuous_browse_v1.available = true;
    await route.fulfill({ response, json: data });
  });
  const facts = async () =>
    await (await page.request.get("/api/__resource/facts", { headers })).json();
  const initialFacts = await facts();
  const system = await browser.newBrowserCDPSession();
  async function rss() {
    const info = await system.send("SystemInfo.getProcessInfo");
    const measured = await (
      await page.request.post("/api/__resource/rss", {
        headers,
        data: { pids: info.processInfo.map((p: { id: number }) => p.id) },
      })
    ).json();
    return { types: info.processInfo, ...measured };
  }
  const resources = async () =>
    page.evaluate(() => Reflect.get(window, "__b3cResources"));
  const metrics = async () =>
    page
      .locator(".image-viewer")
      .evaluate((el) =>
        Object.fromEntries(
          [
            "objects",
            "bytes",
            "operations",
            "peakObjects",
            "peakBytes",
            "peakOperations",
          ].map((k) => [
            k,
            Number(
              (el as HTMLElement).dataset[
                "media" + k[0].toUpperCase() + k.slice(1)
              ],
            ),
          ]),
        ),
      );
  await page.goto("/browse#token=resource-test");
  await expect(page.locator(".browse-card")).toHaveCount(21);
  await expect
    .poll(() =>
      page
        .locator(".browse-card img")
        .evaluateAll((images) =>
          images.every(
            (i) =>
              (i as HTMLImageElement).complete &&
              (i as HTMLImageElement).naturalWidth > 0,
          ),
        ),
    )
    .toBe(true);
  const baseline = await rss();
  expect(baseline.rss).toBeGreaterThan(0);
  const rows: Record<string, unknown>[] = [],
    originals: Record<string, unknown>[] = [];
  let sampling = true,
    phase = "initial";
  const observations: {
    phase: string;
    rss: number;
    types: unknown;
    processes: unknown;
    time: number;
  }[] = [];
  const sampler = (async () => {
    while (sampling) {
      observations.push({ phase, ...(await rss()) });
      await new Promise((r) => setTimeout(r, 50));
    }
  })();
  async function returnAndCheck() {
    await page
      .getByRole("button", { name: "返回浏览结果", exact: true })
      .click();
    await expect(page.locator(".browse-card")).toHaveCount(21);
    await expect
      .poll(async () => {
        const r = await resources();
        return r.pending + r.bitmapLive + r.canvasBackings;
      })
      .toBe(0);
    const immediate = await rss();
    await page.waitForTimeout(2000);
    return { immediate, settled: await rss(), resources: await resources() };
  }
  try {
    for (const busy of [false, true]) {
      await page.request.post("/api/__resource/busy", {
        headers,
        data: { enabled: busy },
      });
      for (const prefetch of [false, true]) {
        phase = `preview-${busy}-${prefetch}`;
        const before = await facts();
        const start = Date.now();
        await page.locator(".browse-card").nth(5).click();
        await expect(
          page.getByLabel("图片画布").locator("canvas"),
        ).toBeVisible();
        const firstDefaultPrefetchMs = Date.now() - start;
        await page
          .getByRole("checkbox", { name: "预加载相邻预览" })
          .setChecked(prefetch);
        await expect(
          page.getByLabel("图片画布").locator("canvas"),
        ).toBeVisible();
        const samples = await page.evaluate(async (count) => {
          const times: number[] = [];
          for (let i = 0; i < count; i++) {
            const old = document
              .querySelector(".zoom-surface canvas")!
              .getAttribute("alt");
            const button = [
              ...document.querySelectorAll<HTMLButtonElement>(".detail button"),
            ].find(
              (b) =>
                b.textContent?.trim() === (i % 2 === 0 ? "下一张" : "上一张"),
            )!;
            const start = performance.now();
            button.click();
            await new Promise<void>((resolve, reject) => {
              const end = performance.now() + 5000;
              const poll = () => {
                const c = document.querySelector<HTMLCanvasElement>(
                  ".zoom-surface canvas",
                );
                if (c && c.getAttribute("alt") !== old && c.width > 0)
                  resolve();
                else if (performance.now() > end)
                  reject(Error("navigation timeout"));
                else setTimeout(poll, 5);
              };
              poll();
            });
            times.push(performance.now() - start);
          }
          return times;
        }, plan.browser_samples_per_prefetch_mode_and_load);
        const measured = await metrics(),
          native = await resources();
        const p95 = [...samples].sort((a, b) => a - b)[94];
        expect(measured.peakObjects).toBeLessThanOrEqual(3);
        expect(measured.peakOperations).toBeLessThanOrEqual(2);
        expect(measured.peakBytes).toBeLessThanOrEqual(
          plan.decode_reservation_bytes,
        );
        expect(
          native.canvasBackings + native.pending + native.bitmapLive,
        ).toBeLessThanOrEqual(3);
        expect(p95).toBeLessThanOrEqual(plan.browser_preview_p95_budget_ms);
        const after = await facts(),
          close = await returnAndCheck();
        if (busy)
          expect(after.background_scans_completed).toBeGreaterThan(
            before.background_scans_completed,
          );
        expect(after.scan_errors).toEqual([]);
        rows.push({
          phase,
          busy,
          prefetch,
          firstDefaultPrefetchMs,
          samples,
          p95,
          measured,
          native,
          before,
          after,
          close,
        });
      }
    }
    await page.request.post("/api/__resource/busy", {
      headers,
      data: { enabled: false },
    });
    phase = "whole-sequence";
    await page.locator(".browse-card").first().click();
    await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
    for (let i = 0; i < 20; i++) {
      const old = await page
        .getByLabel("图片画布")
        .locator("canvas")
        .getAttribute("alt");
      await page.getByRole("button", { name: "下一张", exact: true }).click();
      await expect(
        page.getByLabel("图片画布").locator("canvas"),
      ).not.toHaveAttribute("alt", old!);
    }
    await returnAndCheck();
    for (const name of [
      "image-00.jpg",
      "image-03.jpg",
      "image-19.jpg",
      "image-20.jpg",
    ]) {
      phase = `original-${name}`;
      await page.locator(".browse-card").filter({ hasText: name }).click();
      await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
      await page.getByRole("checkbox", { name: "预加载相邻预览" }).uncheck();
      await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
      const before = await resources(),
        sample = initialFacts.samples.find(
          (x: { name: string }) => x.name === name,
        ),
        start = Date.now();
      await page.getByRole("button", { name: "原尺寸", exact: true }).click();
      if (sample.size[0] * sample.size[1] * 4 > plan.supported_original_bytes) {
        await expect(
          page.getByText("原图超出资源预算，当前仅支持预览。"),
        ).toBeVisible();
        await expect(
          page.getByLabel("图片画布").locator("canvas"),
        ).toHaveAttribute("data-media-owner", /:preview$/);
      } else {
        await expect(
          page.getByLabel("图片画布").locator("canvas"),
        ).toHaveAttribute("data-media-owner", /:original$/);
        expect(
          await page
            .getByLabel("图片画布")
            .locator("canvas")
            .evaluate((c) => [
              (c as HTMLCanvasElement).width,
              (c as HTMLCanvasElement).height,
            ]),
        ).toEqual(sample.size);
      }
      const ms = Date.now() - start,
        measured = await metrics(),
        native = await resources();
      expect(ms).toBeLessThanOrEqual(plan.browser_original_budget_ms);
      expect(measured.peakBytes).toBeLessThanOrEqual(
        plan.decode_reservation_bytes,
      );
      originals.push({
        name,
        ms,
        before,
        native,
        measured,
        sample,
        displayRss: await rss(),
        close: await returnAndCheck(),
      });
    }
  } finally {
    sampling = false;
    await sampler;
  }
  const output = {
    sourceSha256,
    plan,
    browser: browser.version(),
    initialFacts,
    endFacts: await facts(),
    baseline,
    rows,
    originals,
    observations,
    scope:
      "400 warm alternating transitions plus full21 traversal; real originals; 50ms approximate RSS of dynamic CDP process set including GPU/network. No forced GC. OS cache not cleared.",
  };
  writeFileSync(
    "../../docs/reports/M1-B3c-Decode-Resources.json",
    JSON.stringify(output, null, 2),
  );
  expect(
    Math.max(...observations.map((x) => x.rss)) - baseline.rss,
  ).toBeLessThanOrEqual(
    plan.renderer_plus_browser_peak_rss_growth_budget_bytes,
  );
  for (const record of [...rows, ...originals]) {
    const close = record.close as {
      settled: { rss: number };
      resources: {
        canvasBackings: number;
        bitmapLive: number;
        pending: number;
      };
    };
    expect(close.settled.rss - baseline.rss).toBeLessThanOrEqual(
      plan.after_close_rss_growth_budget_bytes,
    );
    expect(
      close.resources.canvasBackings +
        close.resources.bitmapLive +
        close.resources.pending,
    ).toBe(0);
  }
});
