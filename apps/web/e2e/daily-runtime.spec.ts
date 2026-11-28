import { test, expect } from "@playwright/test";

test("R3 settings exposes actual runtime and offline maintenance guidance without writes", async ({
  page,
}) => {
  let writes = 0;
  page.on("request", (r) => {
    if (r.method() === "POST") writes++;
  });
  await page.goto("/settings#token=browser-test-session");
  const panel = page.getByLabel("本机运行与维护", { exact: true });
  await expect(panel.getByText(/数据目录：/)).toBeVisible();
  await expect(panel.getByText(/模型计算关闭/)).toBeVisible();
  await expect(panel.getByText(/PVI.cmd/)).toBeVisible();
  await panel
    .getByRole("button", { name: "刷新运行状态", exact: true })
    .click();
  await expect(panel.getByText(/API 已连接/)).toBeVisible();
  expect(writes).toBe(0);
  await panel.getByRole("button", { name: "查看任务与失败恢复" }).click();
  await expect(page).toHaveURL(/\/jobs$/);
});

test("R3 runtime read failure is visible and a later read restores the actual state", async ({
  page,
}) => {
  let fail = true;
  await page.route("**/api/runtime/status", async (route) => {
    if (fail) return route.abort();
    return route.continue();
  });
  await page.goto("/settings#token=browser-test-session");
  const panel = page.getByLabel("本机运行与维护", { exact: true });
  await expect(panel.getByRole("alert")).toContainText("不代表后台已停止");
  fail = false;
  await panel
    .getByRole("button", { name: "刷新运行状态", exact: true })
    .click();
  await expect(panel.getByText(/数据目录：/)).toBeVisible();
  await expect(panel.getByRole("alert")).toHaveCount(0);
  await page.setViewportSize({ width: 320, height: 740 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
});
