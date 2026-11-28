import { test, expect } from "@playwright/test";
const base = "http://127.0.0.1:8880";
async function open(page: import("@playwright/test").Page) {
  await page.goto(base + "/#token=browser-test-session");
  await page
    .locator("aside")
    .getByRole("button", { name: "设置", exact: true })
    .click();
  const panel = page.getByRole("region", { name: "自动标签基础" });
  await expect(panel.getByLabel("本地模型")).not.toHaveValue("");
  return panel;
}
test("formal automatic tags creates draft, previews scope, predicts and reads legacy metadata", async ({
  page,
}) => {
  const panel = await open(page);
  await panel.getByRole("button", { name: "使用模型默认策略创建草案" }).click();
  await expect(panel.getByLabel("预测草案")).not.toHaveValue("");
  await panel.getByRole("button", { name: "预览处理范围" }).click();
  await expect(panel.getByText(/将处理 6 张/)).toBeVisible();
  await panel.getByRole("button", { name: "确认并开始预测" }).click();
  const article = panel.locator("article").first();
  await expect(article.getByRole("heading")).toContainText("SUCCEEDED", {
    timeout: 15000,
  });
  await article.getByRole("button", { name: "查看处理结果" }).click();
  const results = panel.locator('[aria-label="标签处理结果"]');
  await results.getByRole("button").first().click();
  await expect(results.getByText("test_shape · 预测分数 0.900")).toBeVisible();
  await expect(results.getByText(/尚未发布检索/)).toBeVisible();
  await panel.getByLabel("处理方式").selectOption("import");
  await panel.getByRole("button", { name: "预览处理范围" }).click();
  await panel.getByRole("button", { name: "确认并开始只读导入" }).click();
  await expect(
    panel
      .locator("article")
      .filter({ hasText: "旧标签导入" })
      .first()
      .getByRole("heading"),
  ).toContainText("SUCCEEDED", { timeout: 15000 });
  const response = await page.request.get(base + "/api/assets", {
    headers: { Authorization: "Bearer browser-test-session" },
  });
  let legacyCount = 0;
  for (const a of (await response.json()).items) {
    const r = await page.request.get(base + `/api/assets/${a.asset_id}/tags`, {
      headers: { Authorization: "Bearer browser-test-session" },
    });
    legacyCount += (await r.json()).legacy_observations.length;
  }
  expect(legacyCount).toBe(1);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
});
test("lost profile response can reload and reuse one operation", async ({
  page,
}) => {
  let lost = false;
  const keys: string[] = [];
  await page.route("**/api/tags/prediction-profiles", async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    keys.push(route.request().headers()["idempotency-key"]);
    if (!lost) {
      lost = true;
      await route.fetch();
      await route.abort();
    } else await route.continue();
  });
  let panel = await open(page);
  const before = await page.request.get(
    base + "/api/tags/prediction-profiles",
    { headers: { Authorization: "Bearer browser-test-session" } },
  );
  const count = (await before.json()).items.length;
  await panel.getByRole("button", { name: "使用模型默认策略创建草案" }).click();
  await expect(
    panel.getByRole("button", { name: "重试原标签操作" }),
  ).toBeVisible();
  await page.reload();
  panel = await open(page);
  await panel.getByRole("button", { name: "重试原标签操作" }).click();
  await expect(
    panel.getByRole("button", { name: "重试原标签操作" }),
  ).toHaveCount(0);
  const after = await page.request.get(base + "/api/tags/prediction-profiles", {
    headers: { Authorization: "Bearer browser-test-session" },
  });
  expect((await after.json()).items.length).toBe(count + 1);
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
});

test("acknowledged tag write followed by session expiry clears the workbench", async ({
  page,
}) => {
  const panel = await open(page);
  let acknowledged = false;
  await page.route("**/api/tags/prediction-profiles", async (route) => {
    if (route.request().method() === "POST") {
      const response = await route.fetch();
      acknowledged = true;
      await route.fulfill({ response });
    } else if (acknowledged)
      await route.fulfill({
        status: 401,
        json: {
          error: { code: "SESSION_REQUIRED", message: "session expired" },
        },
      });
    else await route.continue();
  });
  await panel.getByRole("button", { name: "使用模型默认策略创建草案" }).click();
  await expect(panel).toHaveCount(0);
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
});

test("a failed tag result read recovers with GET without creating a new task", async ({
  page,
}) => {
  const panel = await open(page);
  await panel.getByRole("button", { name: "使用模型默认策略创建草案" }).click();
  await expect(
    panel.getByRole("button", { name: "预览处理范围" }),
  ).toBeEnabled();
  const profileId = await panel.getByLabel("预测草案").inputValue();
  await panel.getByRole("button", { name: "预览处理范围" }).click();
  await panel.getByRole("button", { name: "确认并开始预测" }).click();
  const article = panel.locator(`article[data-profile-id="${profileId}"]`);
  await expect(article.getByRole("heading")).toContainText("SUCCEEDED", {
    timeout: 15000,
  });
  let failed = false;
  await page.route("**/api/assets/*/tags?*", async (route) => {
    if (!failed) {
      failed = true;
      await route.fulfill({
        status: 503,
        json: {
          error: { code: "TEMPORARY", message: "synthetic read failure" },
        },
      });
    } else await route.continue();
  });
  await article.getByRole("button", { name: "查看处理结果" }).click();
  await panel
    .locator('[aria-label="标签处理结果"]')
    .getByRole("button")
    .first()
    .click();
  const before = await page.request.get(base + "/api/tags/prediction-runs", {
    headers: { Authorization: "Bearer browser-test-session" },
  });
  await panel.getByRole("button", { name: "重新读取标签" }).click();
  await expect(panel.getByText("test_shape · 预测分数 0.900")).toBeVisible();
  const after = await page.request.get(base + "/api/tags/prediction-runs", {
    headers: { Authorization: "Bearer browser-test-session" },
  });
  expect((await after.json()).items.length).toBe(
    (await before.json()).items.length,
  );
});
