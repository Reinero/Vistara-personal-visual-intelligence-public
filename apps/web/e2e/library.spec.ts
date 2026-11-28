import { test, expect } from "@playwright/test";
import { readFile } from "node:fs/promises";

test("selection, real-size zoom, fallback and private search draft restoration", async ({
  page,
}) => {
  await page.goto("/#token=browser-test-session");
  await expect(page.locator(".asset")).toHaveCount(6);
  await page.getByRole("button", { name: "选择", exact: true }).click();
  await page.getByRole("button", { name: "全选已加载 6 张" }).click();
  await expect(page.getByText("已选 6 张", { exact: true })).toBeVisible();
  await page.locator(".asset").first().click();
  await expect(
    page.getByRole("button", { name: "原尺寸", exact: true }),
  ).toBeEnabled();
  await page.getByRole("button", { name: "原尺寸", exact: true }).click();
  await expect(page.getByLabel("缩放比例")).toHaveText("100%");
  await page.getByRole("button", { name: "放大图片" }).click();
  await expect(page.getByLabel("缩放比例")).toHaveText("125%");
  await page.getByRole("button", { name: "返回图库" }).click();
  await page.getByRole("button", { name: "搜索 待就绪" }).click();
  await page.getByLabel("画面描述").fill("不应进入 URL 的私人查询");
  await page.getByRole("button", { name: "图库", exact: true }).click();
  await page.getByRole("button", { name: "搜索 待就绪" }).click();
  await expect(page.getByLabel("画面描述")).toHaveValue(
    "不应进入 URL 的私人查询",
  );
  expect(page.url()).not.toContain(encodeURIComponent("私人查询"));
  await page.getByRole("button", { name: "图库", exact: true }).click();
  await page.route("**/api/assets/*/content", (route) =>
    route.fulfill({
      status: 409,
      json: { error: { code: "ASSET_CONTENT_CHANGED", message: "changed" } },
    }),
  );
  await page.locator(".asset").first().click();
  await expect(
    page.getByText("原文件当前不可用", { exact: false }),
  ).toBeVisible();
  await expect(page.locator(".original img")).toBeVisible();
  await expect(
    page.getByRole("button", { name: "原尺寸", exact: true }),
  ).toBeDisabled();
});

test("offline annotation exports human judgments without inventing unknown labels", async ({
  page,
}) => {
  const html = await readFile("../../scripts/annotation.html", "utf8");
  const fixture = {
    package_id: "test-package",
    split: "development",
    assets: [
      {
        asset_id: "a",
        image:
          "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jG2kAAAAASUVORK5CYII=",
      },
      { asset_id: "b", image: "" },
    ],
    queries: [{ query_id: "q", text: "blue" }],
  };
  await page.setContent(html.replace("__PACKAGE__", JSON.stringify(fixture)));
  await expect(page.getByLabel("相关性 样本 1")).toBeDisabled();
  await page.locator("#reviewed").check();
  await page.getByLabel("相关性 样本 1").selectOption("2");
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "导出进度" }).click();
  const path = await (await download).path();
  const saved = JSON.parse(await readFile(path!, "utf8"));
  expect(saved.qrels).toEqual({ q: { a: 2 } });
  expect(saved.clusters_reviewed).toBe(false);
  await page.locator("#import").setInputFiles({
    name: "resume.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(saved)),
  });
  await expect(page.getByLabel("相关性 样本 1")).toHaveValue("2");
});
test("late detail response cannot override navigation", async ({ page }) => {
  await page.goto("/#token=browser-test-session");
  await expect(page.locator(".asset")).toHaveCount(6);
  let release!: () => void;
  const gate = new Promise<void>((r) => {
    release = r;
  });
  await page.route(/\/api\/assets\/[^/?]+$/, async (route) => {
    const response = await route.fetch();
    await gate;
    await route.fulfill({ response });
  });
  await page.locator(".asset").first().click();
  await page
    .locator("header")
    .getByRole("button", { name: "任务中心" })
    .click();
  release();
  await expect(
    page.getByRole("heading", { name: "任务中心", exact: true }),
  ).toBeVisible();
  await expect(page.getByRole("heading", { name: "文件位置" })).toHaveCount(0);
});

test("catalog revision invalidates visible assets and session expiry clears UI", async ({
  page,
}) => {
  await page.goto("/#token=browser-test-session");
  await expect(page.locator(".asset")).toHaveCount(6);
  await page.route("**/api/state/revisions", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({
      json: { ...body, catalog_revision: body.catalog_revision + 1 },
    });
  });
  await page.route("**/api/assets?*", (route) =>
    route.fulfill({ json: { items: [], next_cursor: null } }),
  );
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.locator(".asset")).toHaveCount(0);
  await page.route("**/api/libraries", (route) =>
    route.fulfill({
      status: 401,
      json: { error: { code: "SESSION_REQUIRED", message: "expired" } },
    }),
  );
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(
    page.getByRole("heading", { name: "连接本地工作台" }),
  ).toBeVisible();
  await expect(page.locator(".gallery")).toHaveCount(0);
});
test("browse real API thumbnails, inspect asset, theme and task isolation", async ({
  page,
}) => {
  const failures: string[] = [];
  page.on("pageerror", (e) => failures.push(e.message));
  await page.goto("/#token=browser-test-session");
  await expect(page.locator(".asset")).toHaveCount(6);
  await expect(page.locator(".asset img")).toHaveCount(6);
  await expect(page).not.toHaveURL(/token=/);
  await page.screenshot({
    path: "../../docs/reports/M1-library-dark.png",
    fullPage: true,
  });
  await page.getByRole("button", { name: "切换深浅主题" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.locator(".asset").first().click();
  await expect(page.getByRole("heading", { name: "文件位置" })).toBeVisible();
  await expect(page.locator(".original img")).toBeVisible();
  await page.getByRole("button", { name: "返回图库" }).click();
  await page.screenshot({
    path: "../../docs/reports/M1-library-light.png",
    fullPage: true,
  });
  await page
    .locator("header")
    .getByRole("button", { name: "任务中心" })
    .click();
  await expect(
    page.getByText("部分完成", { exact: true }).first(),
  ).toBeVisible();
  await expect(page.getByText("本次未计划").first()).toBeVisible();
  await page.getByText("失败与跳过项").click();
  await expect(
    page.getByText("IMAGE_DECODE_FAILED", { exact: false }),
  ).toBeVisible();
  await page.getByRole("button", { name: "搜索 待就绪" }).click();
  await expect(
    page.getByRole("heading", { name: "视觉编码器尚未就绪" }),
  ).toBeVisible();
  expect(failures).toEqual([]);
  expect(await page.evaluate(() => localStorage.getItem("token"))).toBeNull();
});

test("registration conflict preserves input and restores keyboard focus", async ({
  page,
}) => {
  await page.goto("/#token=browser-test-session");
  await expect(page.locator(".asset")).toHaveCount(6);
  const result = await page.request.get("/api/libraries", {
    headers: { Authorization: "Bearer browser-test-session" },
  });
  const root = (await result.json()).items[0].root;
  const add = page.getByRole("button", { name: "添加图库" });
  await add.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("显示名称")).toBeFocused();
  await dialog.getByLabel("显示名称").fill("duplicate");
  await dialog.getByLabel("绝对目录路径").fill(root);
  await dialog.getByRole("button", { name: "注册图库" }).click();
  await expect(dialog.getByRole("alert")).toContainText("目录已注册");
  await expect(dialog.getByLabel("绝对目录路径")).toHaveValue(root);
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(dialog).not.toBeVisible();
  await expect(add).toBeFocused();
});
