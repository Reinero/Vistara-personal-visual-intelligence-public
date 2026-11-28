import { test, expect, type Page } from "@playwright/test";
const base = "http://127.0.0.1:8882",
  headers = { Authorization: "Bearer browser-test-session" };
async function enable(page: Page) {
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    body.features.continuous_browse_v1.available = true;
    await route.fulfill({ response, json: body });
  });
}
async function start(page: Page) {
  await enable(page);
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
}
test("B3b real catalog crosses page boundary, preserves selection and returns focus", async ({
  page,
}) => {
  await start(page);
  const cards = page.locator(".browse-card"),
    initial = await cards.nth(29).getAttribute("data-browse-asset");
  await cards.nth(29).click();
  await expect(page.getByLabel("连续浏览导航")).toContainText("结果集 42 张");
  await page.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(page).not.toHaveURL(new RegExp(initial!));
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
  await page.getByLabel("图片画布").focus();
  await page.keyboard.press("End");
  await expect(
    page.getByRole("button", { name: "下一张", exact: true }),
  ).toBeDisabled();
  await page.keyboard.press("Home");
  await expect(
    page.getByRole("button", { name: "上一张", exact: true }),
  ).toBeDisabled();
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(cards).toHaveCount(30);
  await expect(page.locator(`[data-browse-asset="${initial}"]`)).toBeFocused();
});

test("B3b stale context revokes image, explicit refresh recovers; no old media fallback", async ({
  page,
}) => {
  await start(page);
  let oldMedia = 0;
  await page.route("**/api/assets/*/content", (route) => {
    oldMedia++;
    return route.continue();
  });
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
  let stale = true;
  await page.route("**/api/browse/navigation", async (route) => {
    if (stale && route.request().postDataJSON().action === "NEXT")
      return route.fulfill({
        status: 409,
        json: {
          error: { code: "NAVIGATION_STALE", message: "synthetic stale" },
        },
      });
    return route.continue();
  });
  await page.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(page.getByText("图片尚未通过导航资格核验")).toBeVisible();
  stale = false;
  await page.getByRole("button", { name: "刷新浏览上下文" }).click();
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
  expect(oldMedia).toBe(0);
  await page.goBack();
  await expect(page.locator(".browse-card")).toHaveCount(30);
});

test("B3b editing does not steal arrows; narrow preview and original are distinct", async ({
  page,
}) => {
  await start(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("连续浏览导航")).toContainText("结果集");
  const url = page.url();
  await page.getByLabel("图片备注", { exact: true }).focus();
  await page.keyboard.press("ArrowRight");
  expect(page.url()).toBe(url);
  await expect(
    page.getByText("当前显示预览；原尺寸需显式读取原图。"),
  ).toBeVisible();
  await page.getByRole("button", { name: "原尺寸", exact: true }).click();
  await expect(page.getByLabel("缩放比例")).toHaveText("100%");
  // 100% is the requested scale, not acknowledgement that original decoding finished.
  await expect(page.getByRole("button", { name: "放大图片" })).toBeEnabled();
  await expect(page.getByLabel("图片画布").locator("canvas")).toHaveAttribute("data-media-owner", /:original$/);
  await page.getByLabel("图片画布").focus();
  await page.keyboard.press("+");
  await expect(page.getByLabel("缩放比例")).not.toHaveText("100%");
  await page.screenshot({
    path: "../../docs/reports/M1-B3b-Narrow.png",
    fullPage: true,
  });
  await page.keyboard.press("Escape");
  await expect(page.locator(".browse-card")).toHaveCount(30);
});

test("B3b missing capability keeps existing single image route", async ({
  page,
}) => {
  await page.goto(base + "/browse#token=browser-test-session");
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("连续浏览导航")).toHaveCount(0);
});

async function get(page: Page, path: string, server = base) {
  const r = await page.request.get(server + path, { headers });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function post(page: Page, path: string, data: object, server = base) {
  const r = await page.request.post(server + path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
test("B3b manual album shares navigation and preserves member selection on Back", async ({
  page,
}) => {
  await enable(page);
  const album = await post(page, "/api/manual-albums", {
    manual_album_schema_version: 1,
    name: "B3b",
  });
  const found = await post(page, "/api/browse/assets", {});
  const selection = await post(page, "/api/asset-selections", {
    selection_schema_version: 1,
    scope: "EXPLICIT_IDS",
    query: {},
    asset_ids: found.items
      .slice(0, 3)
      .map((a: { asset_id: string }) => a.asset_id),
    expected_store_id: found.store_id,
    expected_catalog_revision: found.catalog,
    expected_asset_user_revision: found.asset_user,
  });
  await expect
    .poll(
      async () =>
        (await get(page, "/api/asset-selections/" + selection.selection_id))
          .state,
    )
    .toBe("READY");
  const frozen = await get(
    page,
    "/api/asset-selections/" + selection.selection_id,
  );
  const batch = await post(page, "/api/manual-member-batches", {
    member_batch_schema_version: 1,
    album_id: album.album_id,
    expected_album_revision: album.revision,
    selection_id: frozen.selection_id,
    snapshot_checksum: frozen.snapshot_checksum,
    expected_selection_revision: frozen.revision,
    operation: "ADD",
  });
  await expect
    .poll(
      async () =>
        (await get(page, "/api/manual-member-batches/" + batch.batch_id)).state,
    )
    .toBe("SUCCEEDED");
  await page.goto(
    base + "/manual-albums/" + album.album_id + "#token=browser-test-session",
  );
  await expect(page.getByText(/成员总量 3；可预览 3/)).toBeVisible();
  await page.getByLabel("成员显示范围").selectOption("VISIBLE");
  await page
    .getByRole("button", { name: "查看成员图片 1", exact: true })
    .click();
  await expect(page.getByLabel("连续浏览导航")).toContainText("结果集 3 张");
  await page.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
  await page.goBack();
  await expect(
    page.getByRole("button", { name: "查看成员图片 1", exact: true }),
  ).toBeFocused();
});

test("B3b saved smart album uses saved rule and returns to retained editor", async ({
  page,
}) => {
  const server = "http://127.0.0.1:8883";
  await enable(page);
  const slug = "b3b_" + crypto.randomUUID().replaceAll("-", "");
  await post(
    page,
    "/api/tags/concepts",
    { canonical_name: slug, slug, type: "general" },
    server,
  );
  await post(
    page,
    "/api/__fixture/control",
    { paused: false, taxonomy: true, collections: true },
    server,
  );
  await expect
    .poll(
      async () =>
        (await get(page, "/api/jobs", server)).items.filter(
          (j: { state: string }) => ["QUEUED", "RUNNING"].includes(j.state),
        ).length,
      { timeout: 15000 },
    )
    .toBe(0);
  const ready = await get(page, "/api/tags/projections/readiness", server);
  const build = await post(
    page,
    "/api/tags/projections/rebuild",
    {
      initialization_schema_version: 1,
      mode: "CONFIRMED_ONLY",
      expected_context: ready.context,
      context_checksum: ready.context_checksum,
    },
    server,
  );
  if (build.job_id)
    await expect
      .poll(
        async () =>
          (await get(page, "/api/jobs/" + build.job_id, server)).state,
      )
      .toBe("SUCCEEDED");
  const normalized = await post(
    page,
    "/api/query/normalize",
    { text: "NOT canonical:" + slug },
    server,
  );
  const definition = {
    version: 2,
    name: "B3b smart",
    query_schema_version: 3,
    label_scope: "CONFIRMED",
    prediction_scope: null,
    filter_expression: normalized.expression,
    library_scope: { mode: "ALL_ENABLED", ids: [] },
    include_hidden: false,
    sort: "imported_asc",
  };
  const preview = await post(
    page,
    "/api/albums/preview",
    { definition },
    server,
  );
  const album = await post(
    page,
    "/api/albums",
    { definition, preview_token: preview.preview_token },
    server,
  );
  await page.goto(
    server + "/albums/" + album.album_id + "#token=browser-test-session",
  );
  const cards = page.locator("button.asset");
  await expect(cards).toHaveCount(6);
  const id = await cards.first().getAttribute("data-asset-id");
  await cards.first().click();
  await expect(page.getByLabel("连续浏览导航")).toContainText("结果集 6 张");
  await page.getByRole("button", { name: "下一张", exact: true }).click();
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
  await page.goBack();
  await expect(page.locator(`button[data-asset-id="${id}"]`)).toBeFocused();
  await expect(cards).toHaveCount(6);
});

test("B3b 320px light/dark and 200 percent retain reachable controls", async ({
  page,
}) => {
  await start(page);
  await page.setViewportSize({ width: 320, height: 900 });
  await page.locator(".browse-card").first().click();
  await expect(page.getByLabel("图片画布").locator("img,canvas")).toBeVisible();
  for (const theme of ["dark", "light"]) {
    await page.evaluate((theme) => {
      document.documentElement.dataset.theme = theme;
      document.documentElement.style.fontSize = "200%";
    }, theme);
    await page
      .getByRole("button", { name: "下一张", exact: true })
      .scrollIntoViewIfNeeded();
    await expect(
      page.getByRole("button", { name: "下一张", exact: true }),
    ).toBeVisible();
    await page
      .getByRole("button", { name: "返回浏览结果", exact: true })
      .focus();
    await expect(
      page.getByRole("button", { name: "返回浏览结果", exact: true }),
    ).toBeFocused();
    await page.screenshot({
      path: `../../docs/reports/M1-B3b-320-${theme}.png`,
      fullPage: true,
    });
  }
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(30);
});
