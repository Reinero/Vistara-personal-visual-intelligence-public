import { test, expect } from "@playwright/test";
const libraries = ["甲图库", "乙图库", "丙图库"].map((display_name, i) => ({
  library_id: `lib-${i}`,
  display_name,
  root: `synthetic-${i}`,
  enabled: true,
  revision: 1,
}));

test("multi-library drafts apply explicit backend scope and cancel by keyboard", async ({
  page,
}) => {
  let enabled = true;
  await page.route("**/api/libraries", (r) =>
    r.fulfill({
      json: {
        items: libraries.map((l, i) => ({ ...l, enabled: i !== 0 || enabled })),
      },
    }),
  );
  await page.route("**/api/capabilities", async (r) => {
    const response = await r.fetch();
    await r.fulfill({
      json: { ...(await response.json()), vision_configured: true },
    });
  });
  const searches: string[][] = [];
  await page.route("**/api/search/visual", (r) => {
    searches.push(r.request().postDataJSON().library_ids);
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
  await page.getByLabel("画面描述").fill("合成场景");
  const trigger = page.getByRole("button", {
    name: "搜索图库范围",
    exact: true,
  });
  await trigger.click();
  await page.getByLabel("甲图库", { exact: true }).check();
  await page.getByLabel("乙图库", { exact: true }).check();
  expect(searches).toHaveLength(0);
  await page.getByRole("button", { name: "应用筛选", exact: true }).click();
  await expect.poll(() => searches).toEqual([["lib-0", "lib-1"]]);
  await expect(trigger).toBeFocused();
  await trigger.press("Enter");
  await page.getByLabel("丙图库", { exact: true }).check();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await page
    .locator("form")
    .getByRole("button", { name: "搜索", exact: true })
    .click();
  await expect.poll(() => searches.length).toBe(2);
  expect(searches[1]).toEqual(["lib-0", "lib-1"]);
  enabled = false;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(
    page.getByText("已选图库已停用或不可用", { exact: false }),
  ).toBeVisible();
  await expect(
    page.locator("form").getByRole("button", { name: "搜索", exact: true }),
  ).toBeDisabled();
});

test("gallery scopes do not request until apply and empty explicit selection is refused", async ({
  page,
}) => {
  await page.route("**/api/libraries", (r) =>
    r.fulfill({ json: { items: libraries } }),
  );
  const scopes: string[][] = [];
  await page.route("**/api/assets?*", async (r) => {
    scopes.push(new URL(r.request().url()).searchParams.getAll("library_ids"));
    await r.continue();
  });
  await page.goto("/#token=browser-test-session");
  await expect(page.locator(".asset")).toHaveCount(6);
  await page.getByRole("button", { name: "图库范围", exact: true }).click();
  await page.getByLabel("全部启用图库", { exact: true }).uncheck();
  await expect(
    page.getByRole("button", { name: "应用筛选", exact: true }),
  ).toBeDisabled();
  await page.getByLabel("甲图库", { exact: true }).check();
  await page.getByLabel("乙图库", { exact: true }).check();
  expect(scopes.every((s) => s.length === 0)).toBeTruthy();
  await page.getByRole("button", { name: "应用筛选", exact: true }).click();
  await expect.poll(() => scopes.at(-1)).toEqual(["lib-0", "lib-1"]);
  await page.getByRole("button", { name: "图库范围", exact: true }).click();
  await page.getByLabel("全部启用图库", { exact: true }).check();
  await page.getByLabel("丙图库", { exact: true }).check();
  await expect(page.getByLabel("甲图库", { exact: true })).not.toBeChecked();
  await page.getByRole("button", { name: "应用筛选", exact: true }).click();
  await expect.poll(() => scopes.at(-1)).toEqual(["lib-2"]);
});

test("task history keeps loaded pages on refresh, failure and new head inserts", async ({
  page,
}) => {
  const job = (i: number) => ({
    job_id: `job-${i}`,
    kind: "workflows.library_ingest",
    state: "SUCCEEDED",
    stage: "SCAN",
    checkpoint: { processed: i },
    stages: [],
    error: null,
    cancel_requested: false,
    available_actions: {
      cancel: { allowed: false },
      retry: { allowed: false },
    },
  });
  let rows = Array.from({ length: 45 }, (_, i) => job(45 - i));
  let fail = false;
  await page.route("**/api/jobs?*", (r) => {
    const after = new URL(r.request().url()).searchParams.get("cursor");
    if (fail && after)
      return r.fulfill({
        status: 503,
        json: { error: { code: "TEMPORARY", message: "合成临时故障" } },
      });
    const start = after ? rows.findIndex((j) => j.job_id === after) + 1 : 0;
    const items = rows.slice(start, start + 20);
    return r.fulfill({
      json: {
        items,
        next_cursor: start + 20 < rows.length ? items.at(-1)?.job_id : null,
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
  await expect(page.locator(".job")).toHaveCount(40);
  fail = true;
  await page.getByRole("button", { name: "加载更多任务" }).click();
  await expect(page.getByText("任务读取失败", { exact: false })).toBeVisible();
  await expect(page.locator(".job")).toHaveCount(40);
  fail = false;
  rows.unshift(job(46));
  await page.getByRole("button", { name: "刷新", exact: true }).click();
  await expect(page.locator('[data-job-id="job-6"]')).toBeVisible();
  await expect(page.locator('[data-job-id="job-46"]')).toBeVisible();
  await expect(page.locator(".job")).toHaveCount(46);
});

test("narrow dark and light views stay within viewport and detail keyboard returns focus", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#token=browser-test-session");
  await expect(page.locator(".asset")).toHaveCount(6);
  const first = page.locator(".asset").first();
  const id = await first.getAttribute("data-asset-id");
  await first.focus();
  await first.press("Enter");
  await expect(
    page.getByRole("button", { name: "返回图库", exact: true }),
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.locator(`button[data-asset-id="${id}"]`)).toBeFocused();
  for (const theme of ["dark", "light"]) {
    await page.evaluate(
      (t) => (document.documentElement.dataset.theme = t),
      theme,
    );
    await page.getByRole("button", { name: "图库范围", exact: true }).click();
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBeTruthy();
    await page.keyboard.press("Escape");
  }
  await page.locator("aside").getByRole("button", { name: /^搜索/ }).click();
  await page.getByLabel("画面描述").fill("窄屏合成查询");
  await page.getByRole("button", { name: "搜索图库范围", exact: true }).click();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
  await expect(page.getByText("忽略旧会话响应", { exact: true })).toHaveCount(
    0,
  );
  await page.screenshot({
    path: "../../docs/reports/M1-interactions-narrow-search.png",
    fullPage: true,
  });
  await page.keyboard.press("Escape");
  await page
    .locator("aside")
    .getByRole("button", { name: "任务中心", exact: true })
    .click();
  await expect(page.getByRole("region", { name: "任务历史" })).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
});
