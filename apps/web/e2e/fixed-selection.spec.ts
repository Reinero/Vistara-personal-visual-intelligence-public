import { test, expect, Page } from "@playwright/test";
const base = "http://127.0.0.1:8882",
  headers = { Authorization: "Bearer browser-test-session" };
async function start(page: Page) {
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
}
function panel(page: Page) {
  return page.getByRole("region", { name: "固定选择快照", exact: true });
}
async function ready(page: Page, count: number) {
  await expect(
    panel(page).getByText(new RegExp("已冻结.*固定 " + count + " 张图片")),
  ).toBeVisible();
}

test("B2.1 Shift cross-page selection freezes only selected unique assets", async ({
  page,
}) => {
  await start(page);
  const checks = page.locator(".browse-entry > label input");
  await checks.nth(0).check();
  await checks.nth(2).click({ modifiers: ["Shift"] });
  await expect(
    panel(page).getByText("勾选项 · 3 张唯一图片 · 尚未冻结", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "加载更多浏览结果" }).click();
  await expect(checks).toHaveCount(42);
  await checks.nth(41).check();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await expect(page).toHaveURL(/\/browse\/selections\//);
  await ready(page, 4);
  const url = page.url();
  await page.reload();
  await page.goto(url + "#token=browser-test-session");
  await ready(page, 4);
  expect(await page.locator(".fixed-selection img").count()).toBe(0);
  await panel(page).getByRole("button", { name: "使快照失效" }).click();
  await expect(panel(page).getByText(/已取消.*固定 4 张图片/)).toBeVisible();
});

test("B2.1 current page means last loaded page while all means full applied query", async ({
  page,
}) => {
  await start(page);
  await page.getByRole("button", { name: "加载更多浏览结果" }).click();
  await panel(page)
    .getByRole("button", { name: "选择当前页（最近加载 12 项）", exact: true })
    .click();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await ready(page, 12);
  await panel(page)
    .getByRole("button", { name: "选择当前条件全部（42 项）", exact: true })
    .click();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await ready(page, 42);
  const capabilities = await (
    await page.request.get(base + "/api/capabilities", { headers })
  ).json();
  expect(capabilities.features["assets.batch_organization"].available).toBe(
    true,
  );
  const frozen = await (
    await page.request.get(
      base + "/api/asset-selections/" + page.url().split("/").pop(),
      { headers },
    )
  ).json();
  expect(frozen.usage).toBeNull(); // Freezing alone still performs no organization write.
  expect(capabilities.features["collections.manual_albums"].available).toBe(
    true,
  );
});

test("B2.1 retaining old query selection never appends a new query target", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-entry > label input").first().check();
  await page.getByLabel("文件名或路径包含", { exact: true }).fill("test-1.png");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await panel(page).getByRole("button", { name: "保留原选择并应用" }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await expect(page.locator(".browse-entry > label input")).toBeDisabled();
  await expect(
    panel(page).getByText("保留的是原查询范围", { exact: false }),
  ).toBeVisible();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await ready(page, 1);
  const id = page.url().split("/").pop();
  const snapshot = await (
    await page.request.get(base + "/api/asset-selections/" + id, { headers })
  ).json();
  expect(snapshot.query.path_text).toBe("");
});

test("B2.1 lost creation response resolves after real reload without retaining path text", async ({
  page,
}) => {
  await start(page);
  await page
    .getByLabel("文件名或路径包含", { exact: true })
    .fill("test-17.png");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await panel(page)
    .getByRole("button", { name: "选择当前条件全部（1 项）", exact: true })
    .click();
  let writes = 0;
  await page.route("**/api/asset-selections", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    writes++;
    await route.fetch();
    await route.abort();
  });
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await expect(
    panel(page).getByRole("heading", { name: "固定选择请求待确认" }),
  ).toBeVisible();
  expect(
    await page.evaluate(() =>
      sessionStorage.getItem("pvi.fixed-selection.pending"),
    ),
  ).not.toContain("test-17.png");
  await page.reload();
  await page.goto(base + "/browse#token=browser-test-session");
  await panel(page)
    .getByRole("button", { name: "查证固定选择", exact: true })
    .click();
  await ready(page, 1);
  expect(writes).toBe(1);
});

test("B2.1 an unreceived request retains original IDs and watermarks for same-key reconstruction", async ({
  page,
}) => {
  await start(page);
  await page
    .getByLabel("文件名或路径包含", { exact: true })
    .fill("test-18.png");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await page.locator(".browse-entry > label input").check();
  await page.route("**/api/asset-selections", async (route) =>
    route.request().method() === "POST" ? route.abort() : route.continue(),
  );
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await expect(
    panel(page).getByRole("heading", { name: "固定选择请求待确认" }),
  ).toBeVisible();
  await page.unroute("**/api/asset-selections");
  await page.reload();
  await page.goto(base + "/browse#token=browser-test-session");
  await panel(page)
    .getByRole("button", { name: "查证固定选择", exact: true })
    .click();
  await expect(
    panel(page).getByText("尚无回执不代表未提交", { exact: false }),
  ).toBeVisible();
  await panel(page).getByLabel("原路径关键词", { exact: true }).fill("wrong");
  await panel(page).getByRole("button", { name: "重试原固定选择请求" }).click();
  await expect(
    panel(page).getByText("UNCONFIRMED_OPERATION", { exact: false }),
  ).toBeVisible();
  await panel(page)
    .getByLabel("原路径关键词", { exact: true })
    .fill("test-18.png");
  await panel(page).getByRole("button", { name: "重试原固定选择请求" }).click();
  await ready(page, 1);
});

test("B2.1 clearing the last check releases the old scope and narrow layout remains usable", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-entry > label input").first().check();
  await page.locator(".browse-entry > label input").first().uncheck();
  await page
    .getByLabel("文件名或路径包含", { exact: true })
    .fill("test-19.png");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await expect(page.locator(".browse-entry > label input")).toBeEnabled();
  await page.setViewportSize({ width: 320, height: 800 });
  await page.locator(".browse-entry > label input").focus();
  await page.keyboard.press("Space");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await ready(page, 1);
  await page.screenshot({
    path: "test-results/b2-fixed-selection-narrow.png",
    fullPage: true,
  });
});

test("B2.1 item read errors survive successful snapshot polling", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-entry > label input").first().check();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await ready(page, 1);
  await page.route("**/api/asset-selections/*/items?*", async (route) =>
    route.abort(),
  );
  await panel(page)
    .getByText("查看快照项目与资格状态", { exact: true })
    .click();
  await panel(page).getByRole("button", { name: "刷新快照项目" }).click();
  await expect(
    panel(page).getByText("快照项目读取失败", { exact: false }),
  ).toBeVisible();
  await panel(page).getByRole("button", { name: "刷新快照状态" }).click();
  await expect(
    panel(page).getByText("快照项目读取失败", { exact: false }),
  ).toBeVisible();
});

test("B2.1 mismatched snapshot response cannot enable controls for another selection", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-entry > label input").first().check();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await ready(page, 1);
  const url = page.url(),
    id = url.split("/").pop();
  await page.route("**/api/asset-selections/" + id, async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.selection_id = "wrong-owner";
    await route.fulfill({ json: data });
  });
  await page.reload();
  await page.goto(url + "#token=browser-test-session");
  await expect(
    panel(page).getByText("SELECTION_CONTEXT_MISMATCH", { exact: false }),
  ).toBeVisible();
  await expect(
    panel(page).getByRole("button", { name: "使快照失效" }),
  ).toHaveCount(0);
});

test("B2.1 cancelling an older snapshot does not mark the new draft as saved", async ({
  page,
}) => {
  await start(page);
  const checks = page.locator(".browse-entry > label input");
  await checks.first().check();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await ready(page, 1);
  const url = page.url();
  await checks.nth(1).check();
  await expect(
    panel(page).getByText("勾选项 · 2 张唯一图片 · 尚未冻结", { exact: true }),
  ).toBeVisible();
  await panel(page).getByRole("button", { name: "使快照失效" }).click();
  await expect(panel(page).getByText(/已取消.*固定 1 张图片/)).toBeVisible();
  page.once("dialog", (dialog) => dialog.dismiss());
  await page
    .locator("aside")
    .getByRole("button", { name: "图库", exact: true })
    .click();
  await expect(page).toHaveURL(url);
});

test("B2.1 directory controls cannot replace an unresolved scope confirmation", async ({
  page,
}) => {
  await start(page);
  await page
    .getByLabel("浏览图库", { exact: true })
    .selectOption({ label: "测试图片库" });
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(30);
  await page.locator(".browse-entry > label input").first().check();
  await page.getByLabel("包含子目录图片", { exact: true }).click();
  await expect(
    panel(page).getByRole("group", { name: "选择范围变更" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "库根目录", exact: true }),
  ).toBeDisabled();
  await expect(
    page.getByLabel("包含子目录图片", { exact: true }),
  ).toBeDisabled();
  await panel(page).getByRole("button", { name: "清空选择并应用" }).click();
  await expect(
    page.getByLabel("包含子目录图片", { exact: true }),
  ).not.toBeChecked();
  await expect(
    page.getByRole("heading", { name: "已入库目录：不限目录", exact: true }),
  ).toBeVisible();
});

test("B2.1 wrong-owner creation receipt preserves the pending key until a matching resolve", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-entry > label input").first().check();
  await page.route("**/api/asset-selections", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await expect(
    panel(page).getByRole("heading", { name: "固定选择请求待确认" }),
  ).toBeVisible();
  const original = await page.evaluate(() =>
    sessionStorage.getItem("pvi.pending"),
  );
  await page.route("**/api/operations/resolve", async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.result.context.store_id = "another-store";
    await route.fulfill({ json: data });
  });
  await panel(page)
    .getByRole("button", { name: "查证固定选择", exact: true })
    .click();
  await expect(
    panel(page).getByText("SELECTION_CONTEXT_MISMATCH", { exact: false }),
  ).toBeVisible();
  expect(await page.evaluate(() => sessionStorage.getItem("pvi.pending"))).toBe(
    original,
  );
  expect(
    await page.evaluate(() =>
      sessionStorage.getItem("pvi.fixed-selection.pending"),
    ),
  ).not.toBeNull();
  await page.unroute("**/api/operations/resolve");
  await panel(page)
    .getByRole("button", { name: "查证固定选择", exact: true })
    .click();
  await ready(page, 1);
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
});

test("B2.1 a success response with another explicit selection identity remains unconfirmed", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-entry > label input").first().check();
  await page.route("**/api/asset-selections", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const response = await route.fetch();
    const data = await response.json();
    data.input_identity_hash = "0".repeat(64);
    await route.fulfill({ json: data });
  });
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await expect(
    panel(page).getByRole("heading", { name: "固定选择请求待确认" }),
  ).toBeVisible();
  await expect(
    panel(page).getByText("SELECTION_CONTEXT_MISMATCH", { exact: false }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).not.toBeNull();
  expect(
    await page.evaluate(() =>
      sessionStorage.getItem("pvi.fixed-selection.pending"),
    ),
  ).not.toBeNull();
  await panel(page)
    .getByRole("button", { name: "查证固定选择", exact: true })
    .click();
  await ready(page, 1);
});

test("B2.1 Shift can cross loaded page boundaries and remove exactly the selected interval", async ({
  page,
}) => {
  await start(page);
  const checks = page.locator(".browse-entry > label input");
  await checks.nth(28).check();
  await page.getByRole("button", { name: "加载更多浏览结果" }).click();
  await expect(checks).toHaveCount(42);
  await checks.nth(32).click({ modifiers: ["Shift"] });
  await expect(
    panel(page).getByText("勾选项 · 5 张唯一图片 · 尚未冻结", { exact: true }),
  ).toBeVisible();
  await checks.nth(30).click({ modifiers: ["Shift"] });
  await expect(
    panel(page).getByText("勾选项 · 2 张唯一图片 · 尚未冻结", { exact: true }),
  ).toBeVisible();
  await expect(checks.nth(28)).toBeChecked();
  await expect(checks.nth(29)).toBeChecked();
  await expect(checks.nth(30)).not.toBeChecked();
  await expect(checks.nth(32)).not.toBeChecked();
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await ready(page, 2);
});

test("B2.1 receipt recovery verifies Unicode directory and date without persisting path text", async ({
  page,
}) => {
  await start(page);
  await page
    .getByLabel("浏览图库", { exact: true })
    .selectOption({ label: "测试图片库" });
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await page
    .getByRole("button", { name: "打开目录 测试目录", exact: true })
    .click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await page.getByLabel("修改时间从", { exact: true }).fill("2020-01-01T00:00");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await panel(page)
    .getByRole("button", { name: "选择当前页（最近加载 1 项）", exact: true })
    .click();
  await page.route("**/api/asset-selections", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await expect(
    panel(page).getByRole("heading", { name: "固定选择请求待确认" }),
  ).toBeVisible();
  expect(
    await page.evaluate(() =>
      sessionStorage.getItem("pvi.fixed-selection.pending"),
    ),
  ).not.toContain("测试目录");
  await page.reload();
  await page.goto(base + "/browse#token=browser-test-session");
  await page.route("**/api/operations/resolve", async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.result.query.directory = "另一个目录";
    await route.fulfill({ json: data });
  });
  await panel(page)
    .getByRole("button", { name: "查证固定选择", exact: true })
    .click();
  await expect(
    panel(page).getByText("SELECTION_CONTEXT_MISMATCH", { exact: false }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).not.toBeNull();
  await page.unroute("**/api/operations/resolve");
  await panel(page)
    .getByRole("button", { name: "查证固定选择", exact: true })
    .click();
  await ready(page, 1);
  await expect(
    panel(page).getByText("测试目录", { exact: false }).first(),
  ).toBeVisible();
});

test("B2.1 damaged recovery metadata degrades to lookup-only without losing the original key", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-entry > label input").first().check();
  await page.route("**/api/asset-selections", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await panel(page).getByRole("button", { name: "冻结所选范围" }).click();
  await expect(
    panel(page).getByRole("heading", { name: "固定选择请求待确认" }),
  ).toBeVisible();
  const original = await page.evaluate(() =>
    sessionStorage.getItem("pvi.pending"),
  );
  for (const damaged of [
    "{broken",
    JSON.stringify({
      kind: "CREATE",
      path: "/api/asset-selections",
      base: { query: {} },
    }),
  ]) {
    await page.evaluate(
      (value) => sessionStorage.setItem("pvi.fixed-selection.pending", value),
      damaged,
    );
    await page.reload();
    await page.goto(base + "/browse#token=browser-test-session");
    await expect(
      panel(page).getByRole("button", { name: "查证固定选择", exact: true }),
    ).toBeVisible();
    await expect(
      panel(page).getByRole("button", {
        name: "重试原固定选择请求",
        exact: true,
      }),
    ).toHaveCount(0);
    await expect(
      panel(page).getByText("原输入恢复信息缺失", { exact: false }),
    ).toBeVisible();
    expect(
      await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
    ).toBe(original);
  }
  await panel(page)
    .getByRole("button", { name: "查证固定选择", exact: true })
    .click();
  await ready(page, 1);
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
});
