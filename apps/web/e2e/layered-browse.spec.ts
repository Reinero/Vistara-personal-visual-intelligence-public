import { test, expect, type Page } from "@playwright/test";
const base = "http://127.0.0.1:8885",
  headers = { Authorization: "Bearer browser-test-session" };
async function post(page: Page, path: string, data: object) {
  const r = await page.request.post(base + path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function start(page: Page) {
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch(),
      data = await response.json();
    if (data.features) {
      data.features.continuous_browse_v1.available = true;
      data.features.layered_browse_v1.available = true;
    }
    await route.fulfill({ response, json: data });
  });
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
}
test.afterEach(async ({ page }) => {
  await post(page, "/api/__fixture/control", {
    paused: false,
    collections: true,
    taxonomy: true,
  });
});

test("P2 slider continuously changes layout and uses ready screen renditions without original", async ({
  page,
}) => {
  let originals = 0;
  page.on("request", (r) => {
    if (r.url().includes("/content") || r.url().includes("variant=original"))
      originals++;
  });
  await start(page);
  const slider = page.getByLabel("列表预览大小");
  await slider.fill("350");
  await expect(page.getByText("350px", { exact: true })).toBeVisible();
  await page.locator(".browse-card").first().scrollIntoViewIfNeeded();
  await expect(
    page.locator(".browse-card").first().locator("canvas"),
  ).toBeVisible();
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
  await expect(page.getByText(/屏幕预览/)).toBeVisible();
  await expect
    .poll(async () =>
      Number(
        await page
          .getByLabel("图片画布")
          .locator("canvas")
          .getAttribute("width"),
      ),
    )
    .toBeGreaterThan(512);
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(slider).toHaveValue("350");
  expect(originals).toBe(0);
});

test("P1/P2 old cache missing prepares asynchronously and retains the lower image", async ({
  page,
}) => {
  await post(page, "/api/__fixture/control", { paused: true });
  await post(page, "/api/__fixture/renditions/reset", {});
  await start(page);
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
  await expect(page.getByText(/正在准备适配屏幕的预览/)).toBeVisible();
  expect(
    Number(
      await page.getByLabel("图片画布").locator("canvas").getAttribute("width"),
    ),
  ).toBeLessThanOrEqual(512);
  await post(page, "/api/__fixture/control", { paused: false });
  await expect
    .poll(
      async () =>
        Number(
          await page
            .getByLabel("图片画布")
            .locator("canvas")
            .getAttribute("width"),
        ),
      { timeout: 20000 },
    )
    .toBeGreaterThan(512);
  await expect(page.getByText(/正在准备适配屏幕的预览/)).toHaveCount(0);
});

test("P2 fit2560 is generated after zoom and does not require an original read", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-card").nth(1).click();
  await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
  let originals = 0;
  page.on("request", (r) => {
    if (r.url().includes("variant=original")) originals++;
  });
  await page.getByLabel("图片画布").dblclick();
  await expect
    .poll(
      async () =>
        Math.max(
          ...(await page
            .getByLabel("图片画布")
            .locator("canvas")
            .evaluate((c) => [
              (c as HTMLCanvasElement).width,
              (c as HTMLCanvasElement).height,
            ])),
        ),
      { timeout: 20000 },
    )
    .toBe(2400);
  expect(originals).toBe(0);
});

test("P2 lost preparation response retries the same cache intent", async ({
  page,
}) => {
  await post(page, "/api/__fixture/control", { paused: true });
  await post(page, "/api/__fixture/renditions/reset", {});
  const keys: string[] = [];
  let drop = true;
  await page.route("**/api/browse/renditions", async (route) => {
    keys.push(route.request().headers()["idempotency-key"]);
    if (drop) {
      drop = false;
      await route.fetch();
      return route.abort("failed");
    }
    return route.continue();
  });
  await start(page);
  await page.locator(".browse-card").first().click();
  await expect(
    page.getByRole("button", { name: "重试准备清晰预览" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "重试准备清晰预览" }).click();
  await expect.poll(() => keys.length).toBeGreaterThan(1);
  expect(keys[1]).toBe(keys[0]);
  await post(page, "/api/__fixture/control", { paused: false });
  await expect
    .poll(
      async () =>
        Number(
          await page
            .getByLabel("图片画布")
            .locator("canvas")
            .getAttribute("width"),
        ),
      { timeout: 20000 },
    )
    .toBeGreaterThan(512);
});

test("P1 old-library backfill freezes full query and preserves intent after lost response", async ({
  page,
}) => {
  await start(page);
  await page
    .getByRole("button", { name: "选择当前条件全部（42 项）", exact: true })
    .click();
  await page.getByRole("button", { name: "冻结所选范围", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "准备屏幕预览", exact: true }),
  ).toBeVisible();
  const selectionId = page.url().split("/").pop()!;
  const keys: string[] = [];
  let dropped = false;
  await page.route("**/api/browse/renditions/backfill", async (route) => {
    keys.push(route.request().headers()["idempotency-key"]);
    if (!dropped) {
      dropped = true;
      await route.fetch();
      return route.abort("failed");
    }
    return route.continue();
  });
  await page.getByRole("button", { name: "准备屏幕预览", exact: true }).click();
  await page
    .getByRole("button", { name: "重试准备屏幕预览", exact: true })
    .click();
  await expect(
    page.getByText(
      "屏幕预览准备任务已提交；可在任务中心查看进度、取消或重试。",
      { exact: true },
    ),
  ).toBeVisible();
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
  const frozen = await (
    await page.request.get(base + "/api/asset-selections/" + selectionId, {
      headers,
    })
  ).json();
  expect(frozen.item_count).toBe(42);
  expect(frozen.usage).toBeNull();
  await page.getByRole("button", { name: "打开任务中心", exact: true }).click();
  await expect(page).toHaveURL(/\/jobs$/);
});
