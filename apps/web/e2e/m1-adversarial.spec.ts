import { test, expect } from "@playwright/test";

test("Enter on a scope checkbox must not submit an unapplied search", async ({
  page,
}) => {
  await page.route("**/api/capabilities", async (r) => {
    const response = await r.fetch();
    await r.fulfill({
      json: { ...(await response.json()), vision_configured: true },
    });
  });
  let count = 0;
  await page.route("**/api/search/visual", (r) => {
    count++;
    return r.fulfill({
      json: {
        results: [],
        returned_count: 0,
        generation_id: "fixture",
        warnings: [],
        encoder_fingerprint: "fixture",
      },
    });
  });
  await page.goto("/#token=browser-test-session");
  await page
    .locator("aside")
    .getByRole("button", { name: "搜索", exact: true })
    .click();
  await page.getByLabel("画面描述").fill("合成草稿");
  await page.getByRole("button", { name: "搜索图库范围", exact: true }).click();
  const checkbox = page.getByLabel("全部启用图库", { exact: true });
  await checkbox.focus();
  await checkbox.press("Enter");
  await page.waitForTimeout(200);
  expect(count).toBe(0);
});

test("retry history repeats the failed page instead of silently refreshing page one", async ({
  page,
}) => {
  let failing = true;
  const rows = Array.from({ length: 25 }, (_, i) => ({
    job_id: `job-${i}`,
    kind: "workflows.library_ingest",
    state: "SUCCEEDED",
    stage: "SCAN",
    checkpoint: {},
    stages: [],
    error: null,
    cancel_requested: false,
    available_actions: {
      cancel: { allowed: false },
      retry: { allowed: false },
    },
  }));
  await page.route("**/api/jobs?*", (r) => {
    const after = new URL(r.request().url()).searchParams.get("cursor");
    if (after && failing)
      return r.fulfill({
        status: 503,
        json: { error: { code: "TEMPORARY", message: "合成分页失败" } },
      });
    return r.fulfill({
      json: {
        items: after ? rows.slice(20) : rows.slice(0, 20),
        next_cursor: after ? null : "page-2",
      },
    });
  });
  await page.goto("/#token=browser-test-session");
  await page
    .locator("aside")
    .getByRole("button", { name: "任务中心", exact: true })
    .click();
  await expect(page.locator(".job")).toHaveCount(20);
  await page.getByRole("button", { name: "加载更多任务" }).click();
  await expect(
    page.getByRole("button", { name: "重试读取任务" }),
  ).toBeVisible();
  failing = false;
  await page.getByRole("button", { name: "重试读取任务" }).click();
  await expect(page.locator(".job")).toHaveCount(25);
});

test("leaving task history stops a slow multipage refresh", async ({
  page,
}) => {
  let slow = false,
    calls = 0;
  let release!: () => void;
  const held = new Promise<void>((r) => (release = r));
  const job = (i: number) => ({
    job_id: `job-${i}`,
    kind: "workflows.library_ingest",
    state: "SUCCEEDED",
    stage: "SCAN",
    checkpoint: {},
    stages: [],
    error: null,
    cancel_requested: false,
    available_actions: {
      cancel: { allowed: false },
      retry: { allowed: false },
    },
  });
  await page.route("**/api/jobs?*", async (r) => {
    const after = new URL(r.request().url()).searchParams.get("cursor");
    if (slow) {
      calls++;
      if (!after) await held;
    }
    await r
      .fulfill({
        json: {
          items: Array.from({ length: 20 }, (_, i) =>
            job(i + (after ? 20 : 0)),
          ),
          next_cursor: after ? null : "page-2",
        },
      })
      .catch(() => {});
  });
  await page.goto("/#token=browser-test-session");
  await page
    .locator("aside")
    .getByRole("button", { name: "任务中心", exact: true })
    .click();
  await expect(page.locator(".job")).toHaveCount(20);
  await page.getByRole("button", { name: "加载更多任务" }).click();
  await expect(page.locator(".job")).toHaveCount(40);
  slow = true;
  await page.getByRole("button", { name: "刷新", exact: true }).click();
  await expect.poll(() => calls).toBe(1);
  await page
    .locator("aside")
    .getByRole("button", { name: "图库", exact: true })
    .click();
  release();
  await page.waitForTimeout(200);
  expect(calls).toBe(1);
  await expect(page.locator(".asset")).toHaveCount(6);
});

test("search result focus returns correctly and long scope names fit narrow screens", async ({
  page,
}) => {
  await page.setViewportSize({ width: 360, height: 800 });
  const headers = { Authorization: "Bearer browser-test-session" };
  const response = await page.request.get("/api/assets?limit=1", { headers });
  const asset = (await response.json()).items[0];
  await page.route("**/api/libraries", async (r) => {
    const response = await r.fetch();
    const data = await response.json();
    data.items[0].display_name = "Library_".repeat(35);
    await r.fulfill({ json: data });
  });
  await page.route("**/api/capabilities", async (r) => {
    const response = await r.fetch();
    await r.fulfill({
      json: { ...(await response.json()), vision_configured: true },
    });
  });
  await page.route("**/api/search/visual", (r) =>
    r.fulfill({
      json: {
        results: [{ ...asset, semantic_score: 0.5, visual_rank: 1 }],
        returned_count: 1,
        generation_id: "fixture",
        warnings: [],
        encoder_fingerprint: "fixture",
      },
    }),
  );
  await page.goto("/#token=browser-test-session");
  await page
    .locator("aside")
    .getByRole("button", { name: "搜索", exact: true })
    .click();
  await page.getByLabel("画面描述").fill("合成搜索");
  await page
    .locator("form")
    .getByRole("button", { name: "搜索", exact: true })
    .click();
  const hit = page.locator(`button[data-asset-id="${asset.asset_id}"]`);
  await hit.focus();
  await hit.press("Enter");
  await expect(
    page.getByRole("button", { name: "返回搜索结果", exact: true }),
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(hit).toBeFocused();
  await page.getByRole("button", { name: "搜索图库范围", exact: true }).click();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
});
