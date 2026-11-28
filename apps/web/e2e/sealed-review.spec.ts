import { test, expect } from "@playwright/test";
test.use({ baseURL: "http://127.0.0.1:8878" });

test("slow source reads finish instead of being invalidated by every poll", async ({
  page,
}) => {
  await page.route("**/api/evaluation/retrieval-sources", async (route) => {
    const result = await route.fetch();
    await new Promise((resolve) => setTimeout(resolve, 4100));
    await route.fulfill({ response: result });
  });
  await page.goto("/sealed#token=browser-test-session");
  await expect(
    page.getByRole("heading", { name: "登记测试批", exact: true }),
  ).toBeVisible({ timeout: 7000 });
});

test("acknowledged registration remains confirmed when the following refresh fails", async ({
  page,
}) => {
  let failRefresh = false;
  await page.route("**/api/evaluation/retrieval-sources", (route) =>
    failRefresh ? route.abort("failed") : route.continue(),
  );
  await page.route("**/api/evaluation/retrieval-batches", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const result = await route.fetch();
    expect(result.ok()).toBeTruthy();
    failRefresh = true;
    await route.fulfill({ response: result });
  });
  await page.goto("/sealed#token=browser-test-session");
  await page.getByLabel("受控来源").selectOption("sealed-1");
  await page.getByRole("button", { name: "登记测试批", exact: true }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "操作已确认，但视图刷新失败" }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.sealed.pending")),
  ).toBeNull();
});
