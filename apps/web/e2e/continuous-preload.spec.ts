import { test, expect } from "@playwright/test";
test("B3c previews remain bounded and promotion requalifies the cached copy", async ({
  page,
}) => {
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch(),
      data = await response.json();
    if (data.features) data.features.continuous_browse_v1.available = true;
    await route.fulfill({ response, json: data });
  });
  let heads = 0,
    originals = 0;
  page.on("request", (request) => {
    if (request.url().includes("/api/browse/media?")) {
      if (request.method() === "HEAD") heads++;
      if (new URL(request.url()).searchParams.get("variant") === "original")
        originals++;
    }
  });
  await page.goto("http://127.0.0.1:8882/browse#token=browser-test-session");
  await page.locator(".browse-card").nth(5).click();
  await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
  const viewer = page.locator(".image-viewer");
  await expect(viewer).toHaveAttribute("data-media-objects", "3");
  await expect(viewer).toHaveAttribute("data-media-operations", "0");
  for (let i = 0; i < 8; i++) {
    const previous = await page
      .getByLabel("图片画布")
      .locator("canvas")
      .getAttribute("alt");
    await page
      .getByRole("button", {
        name: i % 2 === 0 ? "下一张" : "上一张",
        exact: true,
      })
      .click();
    await expect(
      page.getByLabel("图片画布").locator("canvas"),
    ).not.toHaveAttribute("alt", previous!);
    expect(
      Number(await viewer.getAttribute("data-media-peak-objects")),
    ).toBeLessThanOrEqual(3);
    expect(
      Number(await viewer.getAttribute("data-media-peak-operations")),
    ).toBeLessThanOrEqual(2);
    expect(
      Number(await viewer.getAttribute("data-media-peak-bytes")),
    ).toBeLessThanOrEqual(128 * 1024 * 1024);
  }
  expect(heads).toBeGreaterThan(0);
  expect(originals).toBe(0);
  await page.getByRole("checkbox", { name: "预加载相邻预览" }).uncheck();
  await expect(viewer).toHaveAttribute("data-media-objects", "1");
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(page.locator(".browse-card").first()).toBeVisible();
  await expect(viewer).toHaveCount(0);
});
