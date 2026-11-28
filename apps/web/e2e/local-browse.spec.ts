import { test, expect, Page } from "@playwright/test";
const headers = { Authorization: "Bearer browser-test-session" };
async function start(page: Page) {
  const assets = (
    await (await page.request.get("/api/assets", { headers })).json()
  ).items;
  for (const a of assets) {
    const route = "/api/assets/" + a.asset_id + "/organization";
    const old = await (await page.request.get(route, { headers })).json();
    await page.request.post(route, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data: { expected_revision: old.revision, favorite: false, note: "" },
    });
  }
  await page.reload();
  await page.goto("/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(6);
}

test("B1 catalog list favorites notes reload and undo work without tagger", async ({
  page,
}) => {
  await start(page);
  await page.getByLabel("浏览显示方式").selectOption("list");
  await expect(page.locator(".browse-list .browse-card")).toHaveCount(6);
  await page.locator(".browse-card").first().click();
  const panel = page.getByRole("region", { name: "收藏与备注", exact: true });
  await panel.getByLabel("收藏此图片").check();
  await panel.getByLabel("图片备注", { exact: true }).fill("保留的合成备注");
  await panel
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    panel.getByText("收藏和备注已保存。", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await page.getByLabel("收藏筛选", { exact: true }).selectOption("true");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await page.locator(".browse-card").click();
  await expect(panel.getByLabel("图片备注", { exact: true })).toHaveValue(
    "保留的合成备注",
  );
  await panel
    .getByRole("button", { name: "撤销上次整理修改", exact: true })
    .click();
  await expect(panel.getByLabel("收藏此图片")).not.toBeChecked();
  await expect(panel.getByLabel("图片备注", { exact: true })).toHaveValue("");
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(0);
  await page.reload();
  await page.goto("/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(6);
});

test("B1 lost organization response resumes after reload without persisting private note", async ({
  page,
}) => {
  await start(page);
  await page.locator(".browse-card").first().click();
  const panel = page.getByRole("region", { name: "收藏与备注", exact: true });
  let writes = 0;
  await page.route("**/api/assets/*/organization", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    writes++;
    await route.fetch();
    await route.abort();
  });
  await panel
    .getByLabel("图片备注", { exact: true })
    .fill("private synthetic note s4-b1");
  await panel
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "查证收藏备注操作" }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => JSON.stringify({ ...sessionStorage })),
  ).not.toContain("private synthetic note s4-b1");
  await page.reload();
  await page.goto("/browse#token=browser-test-session");
  await page.getByRole("button", { name: "查证收藏备注操作" }).click();
  await expect(page.getByLabel("图片备注", { exact: true })).toHaveValue(
    "private synthetic note s4-b1",
  );
  expect(writes).toBe(1);
});

test("B1 stale note cannot overwrite another tab; unsaved navigation prompts", async ({
  page,
}) => {
  await start(page);
  const aid = await page
    .locator(".browse-card")
    .first()
    .getAttribute("data-browse-asset");
  await page.locator(".browse-card").first().click();
  const panel = page.getByRole("region", { name: "收藏与备注", exact: true });
  await expect(panel.getByLabel("图片备注", { exact: true })).toHaveValue("");
  const route = "/api/assets/" + aid + "/organization";
  const old = await (await page.request.get(route, { headers })).json();
  await page.request.post(route, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: {
      expected_revision: old.revision,
      favorite: true,
      note: "other tab",
    },
  });
  await panel.getByLabel("图片备注", { exact: true }).fill("my stale draft");
  await panel
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    panel.getByText("REVISION_CONFLICT", { exact: false }),
  ).toBeVisible();
  expect((await (await page.request.get(route, { headers })).json()).note).toBe(
    "other tab",
  );
  page.once("dialog", (dialog) => dialog.dismiss());
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(panel).toBeVisible();
});

test("B1 field filters are explicit and layout supports keyboard narrow and full screen", async ({
  page,
}) => {
  await start(page);
  await page.getByLabel("文件名或路径包含", { exact: true }).fill("test-1.png");
  await expect(page.locator(".browse-card")).toHaveCount(6);
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await page.getByRole("button", { name: "清空浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(6);
  await page.setViewportSize({ width: 320, height: 800 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
  await page.locator(".browse-card").first().focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("button", { name: "返回浏览结果", exact: true }),
  ).toBeFocused();
  await page.getByRole("button", { name: "全屏查看", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "退出全屏", exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "退出全屏", exact: true }).click();
  await page.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "上一张", exact: true }),
  ).toBeEnabled();
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(page.locator(".browse-card").nth(1)).toBeFocused();
  await page.screenshot({
    path: "test-results/b1-browse-narrow.png",
    fullPage: true,
  });
});

test("B1 a hidden late detail cannot bypass the default visible catalog", async ({
  page,
}) => {
  await start(page);
  const id = await page
    .locator(".browse-card")
    .first()
    .getAttribute("data-browse-asset");
  await page.route("**/api/assets/" + id, async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.hidden = true;
    await route.fulfill({ json: data });
  });
  await page.locator(".browse-card").first().click();
  await expect(
    page.getByText("图片已隐藏，请刷新浏览结果", { exact: true }).last(),
  ).toBeVisible();
  await expect(
    page.getByRole("region", { name: "收藏与备注", exact: true }),
  ).toHaveCount(0);
});

test("B1 review a slow next-image read cannot discard a newly typed note", async ({
  page,
}) => {
  await start(page);
  const ids = await page
    .locator(".browse-card")
    .evaluateAll((nodes) =>
      nodes.map((n) => n.getAttribute("data-browse-asset")),
    );
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("图片备注", { exact: true })).toHaveValue("");
  let release: () => void = () => {};
  const held = new Promise<void>((r) => {
    release = r;
  });
  await page.route("**/api/assets/" + ids[1], async (route) => {
    await held;
    await route.continue();
  });
  await page.getByRole("button", { name: "下一张", exact: true }).click();
  // Editing must be disabled until the navigation decides which asset owns the form.
  await expect(page.getByLabel("图片备注", { exact: true })).toBeDisabled();
  release();
  await expect(page.getByLabel("图片备注", { exact: true })).toBeEnabled();
});

test("B1 review old receipt refreshes current facts and cannot be consumed by generic resolver", async ({
  page,
}) => {
  await start(page);
  const aid = await page
    .locator(".browse-card")
    .first()
    .getAttribute("data-browse-asset");
  await page.locator(".browse-card").first().click();
  const panel = page.getByRole("region", { name: "收藏与备注", exact: true });
  await page.route("**/api/assets/" + aid + "/organization", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await panel
    .getByLabel("图片备注", { exact: true })
    .fill("first acknowledged write");
  await panel
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "查证收藏备注操作" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "查证结果", exact: true }),
  ).toHaveCount(0);
  const path = "/api/assets/" + aid + "/organization";
  const old = await (await page.request.get(path, { headers })).json();
  const other = await page.request.post(path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: {
      expected_revision: old.revision,
      favorite: true,
      note: "newer other tab",
    },
  });
  expect(other.ok()).toBeTruthy();
  await panel.getByRole("button", { name: "查证收藏备注操作" }).click();
  await expect(panel.getByLabel("图片备注", { exact: true })).toHaveValue(
    "newer other tab",
  );
  await expect(
    panel.getByText("收藏和备注已保存。", { exact: true }),
  ).toBeVisible();
});

test("B1 review late recovery GET cannot erase the acknowledged note", async ({
  page,
}) => {
  await start(page);
  const aid = await page
    .locator(".browse-card")
    .first()
    .getAttribute("data-browse-asset");
  await page.locator(".browse-card").first().click();
  const panel = page.getByRole("region", { name: "收藏与备注", exact: true });
  await page.route("**/api/assets/" + aid + "/organization", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await panel
    .getByLabel("图片备注", { exact: true })
    .fill("saved recovery note");
  await panel
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "查证收藏备注操作" }),
  ).toBeVisible();
  await page.unroute("**/api/assets/" + aid + "/organization");
  let release: () => void = () => {};
  const held = new Promise<void>((r) => {
    release = r;
  });
  let reads = 0;
  await page.route("**/api/assets/" + aid + "/organization", async (route) => {
    if (++reads === 1) {
      const response = await route.fetch();
      await held;
      return route.fulfill({ response });
    }
    await route.continue();
  });
  await page.reload();
  await page.goto("/browse#token=browser-test-session");
  await page.getByRole("button", { name: "查证收藏备注操作" }).click();
  await expect(page.getByLabel("图片备注", { exact: true })).toHaveValue(
    "saved recovery note",
  );
  release();
  await page.waitForTimeout(150);
  await expect(page.getByLabel("图片备注", { exact: true })).toHaveValue(
    "saved recovery note",
  );
});

test("B1 review refreshing after save retains loaded pages and return focus", async ({
  page,
}) => {
  await start(page);
  const real = await (
    await page.request.get("/api/assets", { headers })
  ).json();
  const source = real.items[0];
  const fake = Array.from({ length: 30 }, (_, i) => ({
    ...source,
    asset_id: "synthetic-row-" + i,
    relative_path: "row" + i + ".png",
    size: 100,
    mtime_ns: 0,
    favorite: false,
  }));
  await page.route("**/api/browse/assets", async (route) => {
    const body = route.request().postDataJSON();
    await route.fulfill({
      json: body.cursor
        ? {
            items: [
              {
                ...source,
                relative_path: "target.png",
                size: 100,
                mtime_ns: 0,
                favorite: false,
              },
            ],
            total_count: 31,
            next_cursor: null,
          }
        : { items: fake, total_count: 31, next_cursor: "page-two" },
    });
  });
  await page.getByRole("button", { name: "刷新浏览结果", exact: true }).click();
  await page.getByRole("button", { name: "加载更多浏览结果" }).click();
  await expect(page.locator(".browse-card")).toHaveCount(31);
  await page.locator(".browse-card").last().click();
  await page.getByLabel("图片备注", { exact: true }).fill("keep loaded pages");
  await page
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    page.getByText("收藏和备注已保存。", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(31);
  await expect(page.locator(".browse-card").last()).toBeFocused();
});

test("B1 review image metadata failure cannot block a known receipt recovery", async ({
  page,
}) => {
  await start(page);
  const aid = await page
    .locator(".browse-card")
    .first()
    .getAttribute("data-browse-asset");
  await page.locator(".browse-card").first().click();
  await page.route("**/api/assets/" + aid + "/organization", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await page
    .getByLabel("图片备注", { exact: true })
    .fill("receipt independent of preview");
  await page
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "查证收藏备注操作" }),
  ).toBeVisible();
  await page.unroute("**/api/assets/" + aid + "/organization");
  let imageReads = 0;
  await page.route("**/api/assets/" + aid, async (route) => {
    imageReads++;
    await route.abort();
  });
  await page.reload();
  await page.goto("/browse#token=browser-test-session");
  await page.getByRole("button", { name: "查证收藏备注操作" }).click();
  await expect(page.getByLabel("图片备注", { exact: true })).toHaveValue(
    "receipt independent of preview",
  );
  expect(imageReads).toBe(0);
});

test("B1 review acknowledged save stays saved when latest state read fails", async ({
  page,
}) => {
  await start(page);
  const aid = await page
    .locator(".browse-card")
    .first()
    .getAttribute("data-browse-asset");
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("图片备注", { exact: true })).toHaveValue("");
  await page.route("**/api/assets/" + aid + "/organization", async (route) =>
    route.request().method() === "GET" ? route.abort() : route.continue(),
  );
  await page
    .getByLabel("图片备注", { exact: true })
    .fill("saved despite refresh fault");
  await page
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    page.getByText("操作已保存，但当前状态读取失败；请刷新，勿重复提交。"),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "保存收藏与备注", exact: true }),
  ).toBeDisabled();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
  await page.unroute("**/api/assets/" + aid + "/organization");
  await page.getByRole("button", { name: "刷新收藏备注", exact: true }).click();
  await expect(page.getByLabel("图片备注", { exact: true })).toHaveValue(
    "saved despite refresh fault",
  );
});

test("B1 review directory pagination retries the failed page instead of resetting", async ({
  page,
}) => {
  await start(page);
  let failNext = true;
  await page.route("**/api/browse/directories?*", async (route) => {
    const u = new URL(route.request().url());
    if (u.searchParams.has("cursor")) {
      if (failNext) {
        failNext = false;
        return route.abort();
      }
      return route.fulfill({
        json: {
          items: [{ name: "second", relative_path: "second" }],
          next_cursor: null,
        },
      });
    }
    return route.fulfill({
      json: {
        items: [{ name: "first", relative_path: "first" }],
        next_cursor: "next-dir",
      },
    });
  });
  await page
    .getByLabel("浏览图库", { exact: true })
    .selectOption({ label: "测试图片库" });
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await page.getByRole("button", { name: "更多已入库目录" }).click();
  await expect(page.getByText("目录读取失败", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "重试目录" }).click();
  await expect(
    page.getByRole("button", { name: "打开目录 first" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "打开目录 second" }),
  ).toBeVisible();
});

test("B1 review mismatched recovery metadata cannot open a different asset", async ({
  page,
}) => {
  await start(page);
  const ids = await page
    .locator(".browse-card")
    .evaluateAll((nodes) =>
      nodes.map((n) => n.getAttribute("data-browse-asset")),
    );
  await page.locator(".browse-card").first().click();
  await page.route(
    "**/api/assets/" + ids[0] + "/organization",
    async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      await route.fetch();
      await route.abort();
    },
  );
  await page
    .getByLabel("图片备注", { exact: true })
    .fill("original owner only");
  await page
    .getByRole("button", { name: "保存收藏与备注", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "查证收藏备注操作" }),
  ).toBeVisible();
  await page.evaluate((id) => {
    const data = JSON.parse(
      sessionStorage.getItem("pvi.organization.pending")!,
    );
    data.asset = id;
    sessionStorage.setItem("pvi.organization.pending", JSON.stringify(data));
  }, ids[1]);
  await page.reload();
  await page.goto("/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(6);
  await expect(
    page.getByRole("region", { name: "收藏与备注", exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "查证结果", exact: true }),
  ).toBeVisible();
});
