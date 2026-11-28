import { test, expect, type Page, type Locator } from "@playwright/test";
const base = "http://127.0.0.1:8885",
  headers = { Authorization: "Bearer browser-test-session" };
test.use({ deviceScaleFactor: 2, viewport: { width: 1280, height: 900 } });
async function get(page: Page, path: string) {
  const r = await page.request.get(base + path, { headers });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function post(page: Page, path: string, data: object) {
  const r = await page.request.post(base + path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function setup(page: Page) {
  await post(page, "/api/__fixture/control", {
    paused: false,
    collections: true,
    taxonomy: true,
  });
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch(),
      data = await response.json();
    data.features.continuous_browse_v1.available = true;
    data.features.layered_browse_v1.available = true;
    await route.fulfill({ response, json: data });
  });
  let originalRequests = 0;
  page.on("request", (r) => {
    if (r.url().includes("/content") || r.url().includes("variant=original"))
      originalRequests++;
  });
  return () => originalRequests;
}
async function resize(page: Page, card: Locator) {
  const slider = page.getByLabel("列表预览大小");
  await slider.fill("350");
  await expect(slider).toHaveValue("350");
  expect(await page.evaluate(() => devicePixelRatio)).toBe(2);
  await card.scrollIntoViewIfNeeded();
  await expect(card.locator("canvas")).toBeVisible();
  // 350 CSS pixels at DPR2 cannot be satisfied by a 512 rendition.
  await expect
    .poll(
      () =>
        card
          .locator("canvas")
          .evaluate((c) =>
            Math.max(
              (c as HTMLCanvasElement).width,
              (c as HTMLCanvasElement).height,
            ),
          ),
      { timeout: 30000 },
    )
    .toBeGreaterThanOrEqual(700);
}
async function zoomWithoutOriginal(page: Page) {
  const canvas = page.getByLabel("图片画布").locator("canvas");
  await expect(canvas).toBeVisible();
  await page.getByLabel("图片画布").dblclick();
  await expect(canvas).toHaveAttribute("data-media-owner", /:fit2560$/, {
    timeout: 30000,
  });
  expect(
    await canvas.evaluate((c) =>
      Math.max((c as HTMLCanvasElement).width, (c as HTMLCanvasElement).height),
    ),
  ).toBe(2400);
}

test("layered catalog DPR2 resize and zoom preserve fixed selection and return focus", async ({
  page,
}) => {
  const originals = await setup(page);
  await page.goto(base + "/browse#token=browser-test-session");
  const card = page.locator(".browse-card").first();
  await expect(card).toBeVisible();
  const id = await card.getAttribute("data-browse-asset");
  const selected = page.locator(".browse-entry").first().getByRole("checkbox");
  await selected.check();
  await resize(page, card);
  await expect(selected).toBeChecked();
  await card.click();
  await zoomWithoutOriginal(page);
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(page.locator(`[data-browse-asset="${id}"]`)).toBeFocused();
  await expect(selected).toBeChecked();
  await expect(page.getByLabel("列表预览大小")).toHaveValue("350");
  expect(originals()).toBe(0);
});

test("layered manual album DPR2 resize and zoom retain checked member on Back", async ({
  page,
}) => {
  const originals = await setup(page),
    album = await post(page, "/api/manual-albums", {
      manual_album_schema_version: 1,
      name: "Layered manual origins",
    });
  const found = await post(page, "/api/browse/assets", {}),
    ids = found.items.slice(0, 3).map((a: { asset_id: string }) => a.asset_id);
  const selection = await post(page, "/api/asset-selections", {
    selection_schema_version: 1,
    scope: "EXPLICIT_IDS",
    query: {},
    asset_ids: ids,
    expected_store_id: found.store_id,
    expected_catalog_revision: found.catalog,
    expected_asset_user_revision: found.asset_user,
  });
  await expect
    .poll(
      async () =>
        (await get(page, "/api/asset-selections/" + selection.selection_id))
          .state,
      { timeout: 20000 },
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
      { timeout: 20000 },
    )
    .toBe("SUCCEEDED");
  await page.goto(
    base + "/manual-albums/" + album.album_id + "#token=browser-test-session",
  );
  await page.getByLabel("成员显示范围").selectOption("VISIBLE");
  const selected = page.getByRole("checkbox", {
    name: "选择成员 " + ids[0],
    exact: true,
  });
  await selected.check();
  const card = page.getByRole("button", {
    name: "查看成员图片 1",
    exact: true,
  });
  await resize(page, card);
  await card.click();
  await zoomWithoutOriginal(page);
  let dialogs = 0;
  page.on("dialog", async dialog => { dialogs++; await dialog.dismiss(); });
  await page.goBack();
  await expect(card).toBeFocused();
  await expect(selected).toBeChecked();
  await expect(page.getByLabel("成员显示范围")).toHaveValue("VISIBLE");
  await expect(page.getByLabel("列表预览大小")).toHaveValue("350");
  expect(originals()).toBe(0);
  expect(dialogs).toBe(0);
  const retainedURL = page.url();
  await page.getByRole("button", { name: "返回浏览与整理", exact: true }).click();
  await expect.poll(() => dialogs).toBe(1);
  await expect(page).toHaveURL(retainedURL);
  await expect(selected).toBeChecked();
});

test("layered saved smart album DPR2 resize and zoom return to the same saved query", async ({
  page,
}) => {
  test.setTimeout(90000);
  const originals = await setup(page),
    slug = "layered_origins_" + crypto.randomUUID().replaceAll("-", "");
  await post(page, "/api/tags/concepts", {
    canonical_name: slug,
    slug,
    type: "general",
  });
  await expect
    .poll(
      async () =>
        (await get(page, "/api/jobs")).items.filter((j: { state: string }) =>
          ["QUEUED", "RUNNING"].includes(j.state),
        ).length,
      { timeout: 20000 },
    )
    .toBe(0);
  const ready = await get(page, "/api/tags/projections/readiness"),
    build = await post(page, "/api/tags/projections/rebuild", {
      initialization_schema_version: 1,
      mode: "CONFIRMED_ONLY",
      expected_context: ready.context,
      context_checksum: ready.context_checksum,
    });
  if (build.job_id)
    await expect
      .poll(async () => (await get(page, "/api/jobs/" + build.job_id)).state, {
        timeout: 20000,
      })
      .toBe("SUCCEEDED");
  const normalized = await post(page, "/api/query/normalize", {
    text: "NOT canonical:" + slug,
  });
  const definition = {
    version: 2,
    name: "Layered smart origins",
    query_schema_version: 3,
    label_scope: "CONFIRMED",
    prediction_scope: null,
    filter_expression: normalized.expression,
    library_scope: { mode: "ALL_ENABLED", ids: [] },
    include_hidden: false,
    sort: "imported_asc",
  };
  const preview = await post(page, "/api/albums/preview", { definition }),
    album = await post(page, "/api/albums", {
      definition,
      preview_token: preview.preview_token,
    });
  await page.goto(
    base + "/albums/" + album.album_id + "#token=browser-test-session",
  );
  const card = page.locator("button.asset").first();
  await expect(card).toBeVisible();
  const id = await card.getAttribute("data-asset-id"),
    name = await page.getByLabel("相册名称", { exact: true }).inputValue();
  await resize(page, card);
  await card.click();
  await zoomWithoutOriginal(page);
  await page.goBack();
  await expect(page.locator(`button[data-asset-id="${id}"]`)).toBeFocused();
  await expect(page.getByLabel("相册名称", { exact: true })).toHaveValue(name);
  await expect(page.getByLabel("列表预览大小")).toHaveValue("350");
  expect(originals()).toBe(0);
});
