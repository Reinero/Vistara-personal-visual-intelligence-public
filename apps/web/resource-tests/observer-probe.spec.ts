import { test, expect, chromium } from "@playwright/test";
import { readFileSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { configureObserver, type ObserverMode } from "./observer";
const base = "http://127.0.0.1:8890",
  headers = { Authorization: "Bearer resource-test" };
test("observer body-retention isolation, not a P4 acceptance", async () => {
  test.setTimeout(600000);
  const paths = [
    "node_modules/playwright-core/lib/coreBundle.js",
    "resource-tests/observer.ts",
    "resource-tests/observer-probe.spec.ts",
    "../../scripts/browse_resource_server.py",
    "../../pvi_core/workflows/navigation.py",
  ];
  const sourceSha256 = Object.fromEntries(
    paths.map((p) => [
      p,
      createHash("sha256").update(readFileSync(p)).digest("hex"),
    ]),
  );
  const report: { [key: string]: any } = {
    date: "2026-11-03",
    playwright: JSON.parse(
      readFileSync("node_modules/playwright-core/package.json", "utf8"),
    ).version,
    sourceSha256,
    modes: [],
    status: "RUNNING",
    scope:
      "1200 repeated real navigation OPEN JSON fetches per fresh browser; consume and validate JSON without rendering. Not P4, no product flags changed, no forced GC. HTTP/Blob/application caches untouched; default versus zero Inspector response-body preservation versus disabled Network observer on exact Playwright primary session.",
  };
  const save = () =>
    writeFileSync(
      "../../docs/reports/Layered-P4-Observer-Probe.json",
      JSON.stringify(report, null, 2),
    );
  save();
  try {
    for (const mode of [
      "default",
      "zero-body-retention",
      "network-disabled",
    ] as ObserverMode[]) {
      const browser = await chromium.launch(),
        context = await browser.newContext({ extraHTTPHeaders: headers }),
        page = await context.newPage();
      const record: { [key: string]: any } = {
        mode,
        browser: browser.version(),
        samples: [],
      };
      report.modes.push(record);
      try {
        // Network.disable clears Network-agent extra headers. Load this protected
        // fixture document first; measured fetches carry their own explicit bearer.
        if (mode === "network-disabled")
          await page.goto(base + "/api/__resource/lab");
        const observer = await configureObserver(page, mode),
          primary = observer.primary;
        record.observer = observer.evidence;
        let requests = 0,
          responses = 0,
          finished = 0,
          failed = 0,
          lastResponseId = "";
        const pending = new Set<string>();
        primary.on("Network.requestWillBeSent", (e) => {
          if (e.request.url === base + "/api/browse/navigation") {
            requests++;
            pending.add(e.requestId);
          }
        });
        primary.on("Network.responseReceived", (e) => {
          if (e.response.url === base + "/api/browse/navigation") {
            responses++;
            lastResponseId = e.requestId;
          }
        });
        primary.on("Network.loadingFinished", (e) => {
          if (pending.delete(e.requestId)) finished++;
        });
        primary.on("Network.loadingFailed", (e) => {
          if (pending.delete(e.requestId)) failed++;
        });
        const system = await browser.newBrowserCDPSession();
        await primary.send("Performance.enable");
        async function snapshot(label: string) {
          const info = await system.send("SystemInfo.getProcessInfo");
          const r = await context.request.post(base + "/api/__resource/rss", {
            data: { pids: info.processInfo.map((p: { id: number }) => p.id) },
          });
          expect(r.ok()).toBeTruthy();
          const memory = await r.json();
          expect(memory.rss).toBeGreaterThan(0);
          const result = {
            label,
            ...memory,
            types: info.processInfo,
            heap: await primary.send("Performance.getMetrics"),
            dom: await primary.send("Memory.getDOMCounters"),
            events: {
              requests,
              responses,
              finished,
              failed,
              pending: pending.size,
            },
          };
          record.samples.push(result);
          save();
          return result;
        }
        const listing = await context.request.post(
          base + "/api/browse/assets",
          { data: { sort: "name_asc" } },
        );
        expect(listing.ok()).toBeTruthy();
        const listed = await listing.json();
        expect(listed.items.length).toBe(21);
        record.assetId = listed.items[0].asset_id;
        record.totalCount = listed.total_count;
        if (mode !== "network-disabled")
          await page.goto(base + "/api/__resource/lab");
        await expect(page.locator("#lab")).toBeAttached();
        async function proveClick(label: string) {
          await page.locator("#lab").evaluate((el) => {
            const button = document.createElement("button");
            button.textContent = "observer click probe";
            button.onclick = () => {
              el.setAttribute("data-clicked", "yes");
            };
            el.appendChild(button);
          });
          await page
            .getByRole("button", { name: "observer click probe" })
            .click();
          await expect(page.locator("#lab")).toHaveAttribute(
            "data-clicked",
            "yes",
          );
          (record.actionChecks ||= []).push(label);
        }
        if (mode === "network-disabled") await proveClick("before-fetch-click");
        record.initial = await snapshot("initial");
        let cumulativeBytes = 0;
        for (const count of [400, 800]) {
          const result = await page.evaluate(
            async ({ assetId, count }) => {
              let bytes = 0;
              const start = performance.now();
              for (let i = 0; i < count; i++) {
                const response = await fetch("/api/browse/navigation", {
                  method: "POST",
                  headers: {
                    "Content-Type": "application/json",
                    Authorization: "Bearer resource-test",
                  },
                  body: JSON.stringify({
                    version: 1,
                    action: "OPEN",
                    origin: { kind: "CATALOG", filters: { sort: "name_asc" } },
                    current_asset_id: assetId,
                  }),
                });
                if (!response.ok)
                  throw new Error(`navigation status ${response.status}`);
                const raw = await response.text(),
                  value = JSON.parse(raw);
                bytes += new TextEncoder().encode(raw).byteLength;
                if (
                  value.current.asset_id !== assetId ||
                  value.total_count !== 21
                )
                  throw new Error("navigation data mismatch");
              }
              return { bytes, ms: performance.now() - start, completed: count };
            },
            { assetId: record.assetId, count },
          );
          cumulativeBytes += result.bytes;
          record.cumulativeJsonBytes = cumulativeBytes;
          record.lastBatch = result;
          await snapshot(count === 400 ? "400-operations" : "1200-operations");
        }
        if (mode === "network-disabled") {
          expect(requests).toBe(0);
          expect(responses).toBe(0);
          expect(finished).toBe(0);
          expect(failed).toBe(0);
          expect(lastResponseId).toBe("");
          record.bodyProbe = {
            available: false,
            reason:
              "Network observer disabled; no requestId emitted, no body query attempted",
          };
        } else {
          await expect.poll(() => finished).toBe(1200);
          expect(requests).toBe(1200);
          expect(responses).toBe(1200);
          expect(failed).toBe(0);
          expect(lastResponseId).not.toBe("");
          try {
            const body = await primary.send("Network.getResponseBody", {
              requestId: lastResponseId,
            });
            record.bodyProbe = {
              available: true,
              bytes: Buffer.byteLength(body.body),
              base64Encoded: body.base64Encoded,
            };
          } catch (e) {
            record.bodyProbe = { available: false, error: String(e) };
          }
          expect(record.bodyProbe.available).toBe(mode === "default");
          if (mode === "zero-body-retention")
            expect(record.bodyProbe.error).toMatch(
              /evict|No data|No resource|not.*available/i,
            );
        }
        await page.waitForTimeout(2000);
        await snapshot("settled-2s");
        if (mode === "network-disabled") {
          await page.locator("#lab button").evaluate((el) => el.remove());
          await page
            .locator("#lab")
            .evaluate((el) => el.removeAttribute("data-clicked"));
          await proveClick("after-fetch-click");
          await page.goto(base + "/?observer=after", {
            waitUntil: "domcontentloaded",
          });
          await expect(page.locator("#root")).toBeAttached();
          await page.evaluate(() => {
            const lab = document.createElement("main");
            lab.id = "lab";
            document.body.appendChild(lab);
          });
          await proveClick("after-same-origin-goto-click");
          record.sameOriginGoto = true;
        }
        record.events = { requests, responses, finished, failed };
        record.status = "PASS_OBSERVER_MECHANISM_ONLY";
      } catch (e) {
        record.status = "FAILED";
        record.error = String(e);
        throw e;
      } finally {
        await browser.close();
        save();
      }
    }
    report.sourceUnchanged = paths.every(
      (p) =>
        sourceSha256[p] ===
        createHash("sha256").update(readFileSync(p)).digest("hex"),
    );
    expect(report.sourceUnchanged).toBe(true);
    report.status = "PASS_OBSERVER_MECHANISM_ONLY";
  } catch (e) {
    report.status = "INCOMPLETE_OR_FAILED";
    report.error = String(e);
    throw e;
  } finally {
    save();
  }
});
