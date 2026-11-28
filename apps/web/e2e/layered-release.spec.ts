import { test, expect } from "@playwright/test";
const base = "http://127.0.0.1:8885";
test("P4 released capability drives the real gallery without a browser override", async ({
  page,
}) => {
  const response = await page.request.get(base + "/api/capabilities", {
    headers: { Authorization: "Bearer browser-test-session" },
  });
  expect(response.ok()).toBeTruthy();
  const caps = await response.json();
  expect(caps.features.continuous_browse_v1.available).toBe(true);
  expect(caps.features.layered_browse_v1.available).toBe(true);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(base + "/library#token=browser-test-session");
  await page.getByLabel("列表预览大小").fill("300");
  const card = page.locator(".gallery .asset").first();
  await card.scrollIntoViewIfNeeded();
  await expect(card.locator("canvas")).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth + 1,
    ),
  ).toBe(true);
  const original = await card.getAttribute("data-asset-id");
  await card.click();
  await expect(page.getByLabel("连续浏览导航")).toContainText("结果集");
  await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
  await page.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(page).not.toHaveURL(new RegExp(original!));
  await expect(page.getByLabel("图片画布").locator("canvas")).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth + 1,
    ),
  ).toBe(true);
  await page.screenshot({
    path: "../../docs/reports/Layered-P4-Narrow.png",
    fullPage: true,
  });
});
