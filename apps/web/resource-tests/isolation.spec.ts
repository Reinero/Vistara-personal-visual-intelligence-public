import { test, expect, chromium } from "@playwright/test";
import { writeFileSync, readFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";

test("RSS isolation: fresh browser controls distinguish bytes, decoding and application", async ({
  request,
}) => {
  test.setTimeout(600000);
  const base = "http://127.0.0.1:8890",
    headers = { Authorization: "Bearer resource-test" };
  const listing = await (
    await request.post(base + "/api/browse/assets", {
      headers,
      data: { sort: "name_asc" },
    })
  ).json();
  const assets = listing.items.slice(0, 2) as {
    asset_id: string;
    display_name: string;
  }[];
  const urls = assets.map((a) => `/api/assets/${a.asset_id}/thumbnail`);
  const denied = await request.get(
    base + `/api/__resource/cached-thumbnail/${assets[0].asset_id}`,
  );
  expect(denied.status()).toBe(401);
  expect(denied.headers()["cache-control"] || "").not.toContain("max-age");
  const privatePreview = await request.get(
    base + `/api/__resource/cached-thumbnail/${assets[0].asset_id}`,
    { headers },
  );
  expect(privatePreview.headers()["cache-control"]).toBe(
    "private, max-age=600, immutable",
  );
  expect(privatePreview.headers()["vary"]).toContain("Authorization");
  const baseCommit = execFileSync("git", ["rev-parse", "HEAD"], {
    encoding: "utf8",
  }).trim();
  const facts = await (
    await request.get(base + "/api/__resource/facts", { headers })
  ).json();
  const sourceSha256 = Object.fromEntries(
    [
      "resource-tests/isolation.spec.ts",
      "../../scripts/browse_resource_server.py",
      "src/features/library/MediaScheduler.ts",
      "src/features/library/ImageViewer.tsx",
      "src/shared/api.ts",
      "dist/index.html",
    ].map((path) => [
      path,
      createHash("sha256").update(readFileSync(path)).digest("hex"),
    ]),
  );
  const inputManifest = [];
  for (const asset of listing.items) {
    const response = await request.get(
      base + `/api/assets/${asset.asset_id}/thumbnail`,
      { headers },
    );
    expect(response.ok()).toBeTruthy();
    const data = await response.body();
    inputManifest.push({
      asset_id: asset.asset_id,
      name: asset.display_name,
      bytes: data.length,
      width: data.readUInt32BE(16),
      height: data.readUInt32BE(20),
      sha256: createHash("sha256").update(data).digest("hex"),
    });
  }
  const results: Record<string, unknown>[] = [];
  const modes = process.env.PVI_RSS_CASES?.split(",") || [
    "dom_only",
    "fetch_discard",
    "native_stable",
    "blob_img",
    "native_reused",
    "blob_reused",
    "bitmap_canvas",
    "bitmap_painted",
    "app_no_media",
    "app_preview",
  ];
  const output = modes.includes("bitmap_blob_lru8")
    ? "../../docs/reports/Layered-Media-RSS-Bounded-Cache.json"
    : process.env.PVI_RSS_CASES
      ? "../../docs/reports/Layered-Media-RSS-Cache-Comparison.json"
      : "../../docs/reports/Layered-Media-RSS-Isolation.json";
  for (const mode of modes) {
    const browser = await chromium.launch();
    const context = await browser.newContext({
        extraHTTPHeaders: headers,
        viewport: { width: 1440, height: 900 },
      }),
      page = await context.newPage();
    await context.addInitScript(() => {
      const counts = { imageDecodeCalls: 0, bitmapDecodeCalls: 0 };
      Reflect.set(window, "__labDecodeCounts", counts);
      const imageDecode = HTMLImageElement.prototype.decode;
      HTMLImageElement.prototype.decode = function () {
        counts.imageDecodeCalls++;
        return imageDecode.call(this);
      };
      const bitmapDecode = createImageBitmap;
      window.createImageBitmap = ((
        ...args: Parameters<typeof createImageBitmap>
      ) => {
        counts.bitmapDecodeCalls++;
        return Reflect.apply(bitmapDecode, window, args);
      }) as typeof createImageBitmap;
      performance.setResourceTimingBufferSize(5000);
      Reflect.set(window, "__labTimingOverflow", 0);
      performance.addEventListener("resourcetimingbufferfull", () =>
        Reflect.set(
          window,
          "__labTimingOverflow",
          Reflect.get(window, "__labTimingOverflow") + 1,
        ),
      );
    });
    const system = await browser.newBrowserCDPSession(),
      cdp = await context.newCDPSession(page);
    await cdp.send("Performance.enable");
    const sample = async (label: string) => {
      const processes = await system.send("SystemInfo.getProcessInfo");
      const memory = await (
        await request.post(base + "/api/__resource/rss", {
          headers,
          data: {
            pids: processes.processInfo.map((p: { id: number }) => p.id),
          },
        })
      ).json();
      const metrics = await cdp.send("Performance.getMetrics");
      return {
        label,
        processes: processes.processInfo,
        ...memory,
        dom: await cdp.send("Memory.getDOMCounters"),
        jsHeap: metrics.metrics.filter((m: { name: string }) =>
          m.name.startsWith("JSHeap"),
        ),
      };
    };
    let coldSample: Record<string, unknown> | null = null;
    try {
      if (mode.startsWith("app_")) {
        await page.route("**/api/capabilities", async (route) => {
          const response = await route.fetch(),
            data = await response.json();
          data.features.continuous_browse_v1.available = true;
          await route.fulfill({ response, json: data });
        });
        if (mode === "app_no_media")
          await page.route("**/api/browse/navigation", async (route) => {
            const response = await route.fetch(),
              data = await response.json();
            for (const key of ["current", "previous", "next"]) {
              if (data[key]) data[key].preview.available = false;
            }
            await route.fulfill({ response, json: data });
          });
        await page.goto(base + "/browse#token=resource-test");
        await expect(page.locator(".browse-card")).toHaveCount(21);
        await page.getByLabel("浏览排序").selectOption("name_asc");
        await page
          .getByRole("button", { name: "应用浏览条件", exact: true })
          .click();
        await expect
          .poll(() =>
            page
              .locator(".browse-card img")
              .evaluateAll((nodes) =>
                nodes.every(
                  (n) =>
                    (n as HTMLImageElement).complete &&
                    (n as HTMLImageElement).naturalWidth > 0,
                ),
              ),
          )
          .toBe(true);
        coldSample = await sample("cold-gallery-ready");
        await page.locator(".browse-card").first().click();
        await expect(page.getByLabel("连续浏览导航")).toContainText(
          "结果集 21 张",
        );
        if (mode === "app_preview") {
          await expect(
            page.getByLabel("图片画布").locator("canvas"),
          ).toBeVisible();
          await page
            .getByRole("checkbox", { name: "预加载相邻预览" })
            .uncheck();
        }
      } else await page.goto(base + "/api/__resource/lab");
      const samples = [
        ...(coldSample ? [coldSample] : []),
        await sample("initial"),
      ];
      let total = 0;
      for (const batch of [100, 300, 800]) {
        await page.evaluate(
          async ({ mode, urls, batch }) => {
            const host = document.getElementById("lab");
            const reusable = mode.endsWith("_reused") ? new Image() : null;
            let previousUrl: string | null = null;
            if (reusable) host!.appendChild(reusable);
            const canvas = mode.startsWith("bitmap_")
              ? document.createElement("canvas")
              : null;
            if (canvas) host!.appendChild(canvas);
            const bitmapContext = canvas?.getContext("bitmaprenderer");
            let encoded: Map<string, { blob: Blob; url: string }> | null = null;
            if (mode === "blob_cached" || mode.startsWith("bitmap_blob_")) {
              encoded = Reflect.get(window, "__labEncoded") || new Map();
              Reflect.set(window, "__labEncoded", encoded);
              for (const url of mode === "bitmap_blob_lru8" ? [] : urls)
                if (!encoded!.has(url)) {
                  const blob = await (await fetch(url)).blob();
                  encoded!.set(url, { blob, url: URL.createObjectURL(blob) });
                }
            }
            for (let i = 0; i < batch; i++) {
              const url = mode.startsWith("native_cached")
                ? urls[i % urls.length]
                    .replace(
                      "/api/assets/",
                      "/api/__resource/cached-thumbnail/",
                    )
                    .replace("/thumbnail", "")
                : urls[i % urls.length];
              if (mode === "bitmap_blob_lru8") {
                const counters = Reflect.get(window, "__labCacheCounts") || {
                  hits: 0,
                  misses: 0,
                  evictions: 0,
                };
                Reflect.set(window, "__labCacheCounts", counters);
                if (!encoded!.has(url)) {
                  counters.misses++;
                  const blob = await (await fetch(url)).blob();
                  while (
                    encoded!.size &&
                    (encoded!.size >= 8 ||
                      [...encoded!.values()].reduce(
                        (n, v) => n + v.blob.size,
                        0,
                      ) +
                        blob.size >
                        2 * 1024 * 1024)
                  ) {
                    counters.evictions++;
                    const oldest = encoded!.keys().next().value!;
                    URL.revokeObjectURL(encoded!.get(oldest)!.url);
                    encoded!.delete(oldest);
                  }
                  if (blob.size > 2 * 1024 * 1024)
                    throw Error("probe item exceeds compressed-cache budget");
                  encoded!.set(url, { blob, url: URL.createObjectURL(blob) });
                } else counters.hits++;
                const cached = encoded!.get(url)!;
                encoded!.delete(url);
                encoded!.set(url, cached);
                const prior = Reflect.get(window, "__labCachePeak") || {
                  entries: 0,
                  bytes: 0,
                };
                Reflect.set(window, "__labCachePeak", {
                  entries: Math.max(prior.entries, encoded!.size),
                  bytes: Math.max(
                    prior.bytes,
                    [...encoded!.values()].reduce((n, v) => n + v.blob.size, 0),
                  ),
                });
              }
              if (mode === "dom_only") {
                host!.textContent = String(i);
              } else if (mode === "fetch_discard") {
                await (await fetch(url)).blob();
              } else if (
                mode === "native_stable" ||
                mode === "blob_img" ||
                mode === "native_cached" ||
                mode === "blob_cached" ||
                mode.endsWith("_reused")
              ) {
                const image = reusable || new Image();
                const blobUrl =
                  mode === "blob_cached"
                    ? encoded!.get(url)!.url
                    : mode.startsWith("blob_")
                      ? URL.createObjectURL(await (await fetch(url)).blob())
                      : null;
                image.src = blobUrl || url;
                await image.decode();
                host!.appendChild(image);
                if (reusable) {
                  if (previousUrl) URL.revokeObjectURL(previousUrl);
                  previousUrl = blobUrl;
                } else {
                  image.remove();
                  image.removeAttribute("src");
                  if (blobUrl && mode !== "blob_cached")
                    URL.revokeObjectURL(blobUrl);
                }
              } else if (mode.startsWith("bitmap_")) {
                const bitmap = await createImageBitmap(
                  mode.startsWith("bitmap_blob_")
                    ? encoded!.get(url)!.blob
                    : await (await fetch(url)).blob(),
                );
                canvas!.width = bitmap.width;
                canvas!.height = bitmap.height;
                bitmapContext!.transferFromImageBitmap(bitmap);
                bitmap.close();
                if (mode === "bitmap_painted")
                  await new Promise<void>((resolve) =>
                    requestAnimationFrame(() =>
                      requestAnimationFrame(() => resolve()),
                    ),
                  );
                bitmapContext!.transferFromImageBitmap(null);
                canvas!.width = canvas!.height = 0;
              } else {
                const heading =
                  document.querySelector(".detail .panel h2")!.textContent;
                const button = [
                  ...document.querySelectorAll<HTMLButtonElement>(
                    ".detail button",
                  ),
                ].find(
                  (b) =>
                    b.textContent?.trim() ===
                    (i % 2 === 0 ? "下一张" : "上一张"),
                )!;
                if (button.disabled) throw Error("unexpected boundary/busy");
                button.click();
                await new Promise<void>((resolve, reject) => {
                  const end = performance.now() + 5000;
                  const poll = () => {
                    const title =
                      document.querySelector(".detail .panel h2")?.textContent;
                    const status = document.querySelector(
                      '[aria-label="连续浏览导航"] [role="status"]',
                    )?.textContent;
                    const ready =
                      mode === "app_no_media" ||
                      document.querySelector<HTMLCanvasElement>(
                        ".zoom-surface canvas",
                      )?.width;
                    if (
                      title !== heading &&
                      ready &&
                      status?.includes("结果集")
                    )
                      resolve();
                    else if (performance.now() > end)
                      reject(Error("navigation timeout"));
                    else setTimeout(poll, 2);
                  };
                  poll();
                });
              }
            }
            canvas?.remove();
            reusable?.remove();
            reusable?.removeAttribute("src");
            if (previousUrl) URL.revokeObjectURL(previousUrl);
          },
          {
            mode,
            urls:
              mode === "bitmap_blob_lru8"
                ? listing.items.map(
                    (a: { asset_id: string }) =>
                      `/api/assets/${a.asset_id}/thumbnail`,
                  )
                : urls,
            batch,
          },
        );
        total += batch;
        samples.push(await sample(`${total}-operations`));
      }
      await page.evaluate(() => {
        const cache = Reflect.get(window, "__labEncoded") as
          Map<string, { url: string }> | undefined;
        if (cache) {
          for (const value of cache.values()) URL.revokeObjectURL(value.url);
          cache.clear();
          Reflect.deleteProperty(window, "__labEncoded");
        }
      });
      if (mode.startsWith("app_"))
        await page
          .getByRole("button", { name: "返回浏览结果", exact: true })
          .click();
      await page.waitForTimeout(2000);
      samples.push(await sample("settled-2s"));
      await page.waitForTimeout(8000);
      samples.push(await sample("settled-10s"));
      // Diagnostic only, after all natural measurements; not acceptance evidence.
      await cdp.send("HeapProfiler.collectGarbage");
      samples.push(await sample("diagnostic-forced-gc"));
      const transport = await page.evaluate(() => {
        const entries = performance.getEntriesByType(
          "resource",
        ) as PerformanceResourceTiming[];
        return {
          entries: entries.length,
          transferredBytes: entries.reduce((n, e) => n + e.transferSize, 0),
          zeroTransfer: entries.filter((e) => e.transferSize === 0).length,
          overflow: Reflect.get(window, "__labTimingOverflow"),
        };
      });
      const cachePeak = await page.evaluate(
        () => Reflect.get(window, "__labCachePeak") || null,
      );
      if (cachePeak) {
        expect(cachePeak.entries).toBeLessThanOrEqual(8);
        expect(cachePeak.bytes).toBeLessThanOrEqual(2 * 1024 * 1024);
      }
      const decodeCounts = await page.evaluate(() =>
        Reflect.get(window, "__labDecodeCounts"),
      );
      const cacheCounts = await page.evaluate(
        () => Reflect.get(window, "__labCacheCounts") || null,
      );
      expect(transport.overflow).toBe(0);
      results.push({
        mode,
        browser: browser.version(),
        samples,
        transport,
        cachePeak,
        cacheCounts,
        decodeCounts,
        workingSet: mode === "bitmap_blob_lru8" ? listing.items.length : 2,
        inputs:
          mode === "bitmap_blob_lru8"
            ? inputManifest
            : inputManifest.slice(0, 2),
      });
      writeFileSync(
        output,
        JSON.stringify(
          {
            date: "2026-11-02",
            source:
              "fresh browser per case; two identical <=512px inputs except LRU uses all21; no forced GC until final diagnostic; native_cached uses private HTTP caching; test context supplies bearer (not production img auth)",
            facts,
            sourceSha256,
            baseCommit,
            assets,
            results,
          },
          null,
          2,
        ),
      );
    } finally {
      await browser.close();
    }
  }
});
