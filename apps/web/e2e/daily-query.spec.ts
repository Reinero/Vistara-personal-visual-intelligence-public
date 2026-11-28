import { test, expect, type Page } from "@playwright/test";

const headers = { Authorization: "Bearer browser-test-session" };
const taggedBase = "http://127.0.0.1:8885";
async function get(page: Page, base: string, path: string) {
  const r = await page.request.get(base + path, { headers });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function post(page: Page, base: string, path: string, data: object) {
  const r = await page.request.post(base + path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function confirmed(page: Page, legacyDiscovery = false) {
  const slug = "daily_" + crypto.randomUUID().replaceAll("-", "");
  const concept = await post(page, taggedBase, "/api/tags/concepts", {
    canonical_name: slug,
    slug,
    type: "general",
  });
  const assets = await page.request.post(taggedBase + "/api/browse/assets", {
    headers,
    data: { path_text: "test-1.png" },
  });
  const asset = (await assets.json()).items[0];
  await post(page, taggedBase, "/api/tags/corrections/v2", {
    asset_id: asset.asset_id,
    target_key: { concept_id: concept.concept_id },
    event_format_version: 2,
    scope: "GLOBAL",
    action: "ADD_CONFIRMED",
    expected_target_revision: 0,
  });
  await expect
    .poll(
      async () => {
        const jobs = await get(page, taggedBase, "/api/jobs");
        return jobs.items.filter((j: { state: string }) =>
          ["QUEUED", "RUNNING"].includes(j.state),
        ).length;
      },
      { timeout: 15000 },
    )
    .toBe(0);
  const ready = await get(page, taggedBase, "/api/tags/projections/readiness");
  if (ready.available_actions.prepare_confirmed.allowed) {
    await post(page, taggedBase, "/api/tags/projections/rebuild", {
      initialization_schema_version: 1,
      mode: "CONFIRMED_ONLY",
      expected_context: ready.context,
      context_checksum: ready.context_checksum,
    });
  }
  await expect
    .poll(async () => {
      const r = await page.request.post(taggedBase + "/api/browse/query", {
        headers,
        data: {
          filters: {},
          filter_query: `canonical:${slug}`,
          query_schema_version: 3,
          label_scope: "CONFIRMED",
          prediction_scope: null,
        },
      });
      return r.ok() ? (await r.json()).total_count : await r.text();
    })
    .toBe(1);
  if (legacyDiscovery) {
    await page.route("**/api/tags/source-set-state", (route) =>
      route.fulfill({
        status: 404,
        json: { error: { code: "NOT_FOUND", message: "legacy discovery" } },
      }),
    );
    await page.route("**/api/tags/model-sources?*", (route) =>
      route.fulfill({
        status: 404,
        json: { error: { code: "NOT_FOUND", message: "legacy discovery" } },
      }),
    );
  }
  await page.goto(taggedBase + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
  await page
    .getByLabel("浏览标签范围", { exact: true })
    .selectOption("CONFIRMED");
  await page
    .getByLabel("浏览标签条件", { exact: true })
    .fill(`canonical:${slug}`);
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  return { slug, asset };
}

test("R2 pure catalog conditions save a v3 dynamic album with taxonomy disabled", async ({
  page,
}) => {
  const base = "http://127.0.0.1:8882";
  const pageErrors: string[] = [];
  page.on("pageerror", (e) => pageErrors.push(e.message));
  page.on("dialog", (d) => d.accept());
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
  await page.getByLabel("文件名或路径包含", { exact: true }).fill("test-1.png");
  await page.getByLabel("浏览排序", { exact: true }).selectOption("name_asc");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await page
    .getByRole("button", { name: "将已应用条件保存为智能相册" })
    .click();
  await expect(page.getByLabel("保存基础与标签组合条件")).toBeChecked();
  await expect(
    page.getByLabel("文件名或路径包含", { exact: true }),
  ).toHaveValue("test-1.png");
  await page.getByLabel("相册名称", { exact: true }).fill("R2纯基础无模型");
  await page.getByRole("button", { name: "预览相册规则", exact: true }).click();
  await expect(page.getByText(/预览匹配 1 张/)).toBeVisible();
  await page.getByRole("button", { name: "保存相册规则", exact: true }).click();
  await expect(
    page.getByText("修改已保存。成员是动态结果，请刷新读取。", { exact: true }),
  ).toBeVisible();
  await page
    .locator(".album-list")
    .getByRole("button", { name: /R2纯基础无模型/ })
    .click();
  await expect(page).toHaveURL(/\/albums\/[^/]+$/);
  const url = page.url();
  const a = await get(page, base, "/api/albums/" + url.split("/").pop());
  expect(a.definition.version).toBe(3);
  expect(a.definition.browse_filters.path_text).toBe("test-1.png");
  expect(a.definition.sort).toBe("name_asc");
  expect(a.definition.filter_expression.root).toBeNull();
  await page.reload();
  await page.goto("about:blank");
  await page.goto(url + "#token=browser-test-session");
  await expect(page.getByLabel("相册名称", { exact: true })).toHaveValue(
    "R2纯基础无模型",
  );
  await expect(
    page.getByRole("button", { name: "刷新相册成员", exact: true }),
  ).toBeEnabled();
  expect(pageErrors).toEqual([]);
  expect((await get(page, base, `/api/albums/${a.album_id}/items`)).count).toBe(
    1,
  );
});

test("R2 mixed query keeps draft separate and freezes explicit IDs instead of a base-query page", async ({
  page,
}) => {
  const { slug, asset } = await confirmed(page);
  const fixed = page.getByRole("region", { name: "固定选择快照", exact: true });
  await expect(
    fixed.getByRole("button", { name: /选择当前条件全部/ }),
  ).toBeDisabled();
  await page
    .getByLabel("浏览标签条件", { exact: true })
    .fill(`NOT canonical:${slug}`);
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await expect(page.getByText(/筛选草稿尚未应用/)).toBeVisible();
  await fixed.getByRole("button", { name: /选择当前页/ }).click();
  const sent = page.waitForRequest(
    (r) => r.url().endsWith("/api/asset-selections") && r.method() === "POST",
  );
  await fixed
    .getByRole("button", { name: "冻结所选范围", exact: true })
    .click();
  const body = (await sent).postDataJSON();
  expect(body.scope).toBe("EXPLICIT_IDS");
  expect(body.asset_ids).toEqual([asset.asset_id]);
  await expect(fixed.getByText(/已冻结.*固定 1 张图片/)).toBeVisible();
  await expect(
    fixed.getByRole("button", { name: "批量标签纠错（最多200张）" }),
  ).toBeVisible();
});

test("R2 mixed condition changes require clearing the previous selection", async ({
  page,
}) => {
  const { slug } = await confirmed(page);
  await page.locator(".browse-entry > label input").first().check();
  await page
    .getByLabel("浏览标签条件", { exact: true })
    .fill(`NOT canonical:${slug}`);
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.getByRole("group", { name: "选择范围变更" })).toBeVisible();
  await expect(
    page.getByRole("button", { name: "保留原选择并应用" }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "清空选择并应用" }).click();
  await expect(page.locator(".browse-card")).toHaveCount(30);
  await expect(page.getByText(/41 张匹配图片/)).toBeVisible();
});

test("R2 mixed applied filters survive smart album save and query navigation", async ({
  page,
}) => {
  page.on("dialog", (d) => d.accept());
  const { slug } = await confirmed(page);
  await page.getByLabel("文件名或路径包含", { exact: true }).fill("test-1.png");
  await page.getByLabel("浏览排序", { exact: true }).selectOption("name_asc");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  const nav = page.waitForRequest(
    (r) => r.url().endsWith("/api/browse/navigation") && r.method() === "POST",
  );
  await page.locator(".browse-card").first().click();
  expect((await nav).postDataJSON().origin.kind).toBe("QUERY");
  await page.getByRole("button", { name: "返回浏览结果", exact: true }).click();
  await expect(page.getByLabel("浏览标签条件", { exact: true })).toHaveValue(
    `canonical:${slug}`,
  );
  await page
    .getByRole("button", { name: "将已应用条件保存为智能相册" })
    .click();
  await page.getByLabel("相册名称", { exact: true }).fill("R2混合规则");
  await page.getByRole("button", { name: "预览相册规则", exact: true }).click();
  await expect(page.getByText(/预览匹配 1 张/)).toBeVisible();
  await page.getByRole("button", { name: "保存相册规则", exact: true }).click();
  await expect(
    page.getByText("修改已保存。成员是动态结果，请刷新读取。", { exact: true }),
  ).toBeVisible();
  await page
    .locator(".album-list")
    .getByRole("button", { name: /R2混合规则/ })
    .click();
  await expect(page).toHaveURL(/\/albums\/[^/]+$/);
  const a = await get(
    page,
    taggedBase,
    "/api/albums/" + page.url().split("/").pop(),
  );
  expect(a.definition.version).toBe(3);
  expect(a.definition.browse_filters.path_text).toBe("test-1.png");
  expect(a.definition.filter_expression.root.value).toBe(slug);
  expect(
    (await get(page, taggedBase, `/api/albums/${a.album_id}/items`)).count,
  ).toBe(1);
});

test("R2 lost v3 save before server receipt restores exact private text with the original key", async ({
  page,
}) => {
  const base = "http://127.0.0.1:8882";
  page.on("dialog", (d) => d.accept());
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
  await page.getByLabel("文件名或路径包含", { exact: true }).fill("test-1.png");
  await page.getByRole("button", { name: "应用浏览条件", exact: true }).click();
  await expect(page.locator(".browse-card")).toHaveCount(1);
  await page
    .getByRole("button", { name: "将已应用条件保存为智能相册" })
    .click();
  await page.getByLabel("相册名称", { exact: true }).fill("R2丢失原请求");
  await page.getByRole("button", { name: "预览相册规则", exact: true }).click();
  await expect(page.getByText(/预览匹配 1 张/)).toBeVisible();
  let first = true;
  let key = "";
  let original: unknown;
  await page.route("**/api/albums", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    if (first) {
      first = false;
      key = route.request().headers()["idempotency-key"];
      original = route.request().postDataJSON();
      return route.abort();
    }
    expect(route.request().headers()["idempotency-key"]).toBe(key);
    expect(route.request().postDataJSON()).toEqual(original);
    return route.continue();
  });
  await page.getByRole("button", { name: "保存相册规则", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "查证相册修改" }),
  ).toBeVisible();
  const metadata = await page.evaluate(() =>
    sessionStorage.getItem("pvi.albums.pending"),
  );
  expect(metadata).not.toContain("test-1.png");
  await page.reload();
  await page.goto(base + "/albums#token=browser-test-session");
  await page.getByRole("button", { name: "查证相册修改" }).click();
  await expect(
    page.getByRole("button", { name: "按重新填写的原输入同键重试" }),
  ).toBeVisible();
  await page.getByLabel("相册名称", { exact: true }).fill("R2丢失原请求");
  await page
    .getByLabel("原文件名或路径关键词", { exact: true })
    .fill("wrong.png");
  await page
    .getByRole("button", { name: "按重新填写的原输入同键重试" })
    .click();
  await expect
    .poll(() =>
      page.evaluate(() => sessionStorage.getItem("pvi.albums.pending")),
    )
    .toBe(metadata);
  await page
    .getByLabel("原文件名或路径关键词", { exact: true })
    .fill("test-1.png");
  await page
    .getByRole("button", { name: "按重新填写的原输入同键重试" })
    .click();
  await expect(
    page.getByText("修改已保存。成员是动态结果，请刷新读取。", { exact: true }),
  ).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => sessionStorage.getItem("pvi.pending")))
    .toBeNull();
  const all = await get(page, base, "/api/albums");
  expect(
    all.items.filter((a: { name: string }) => a.name === "R2丢失原请求"),
  ).toHaveLength(1);
});

test("R2 saving an applied legacy query does not silently upgrade after source discovery changes", async ({
  page,
}) => {
  page.on("dialog", (d) => d.accept());
  await confirmed(page, true);
  await page.unroute("**/api/tags/source-set-state");
  await page.unroute("**/api/tags/model-sources?*");
  const state = page.waitForResponse(
    (r) => r.url().endsWith("/api/tags/source-set-state") && r.status() === 200,
  );
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await state;
  await page
    .getByRole("button", { name: "将已应用条件保存为智能相册" })
    .click();
  await page.getByLabel("相册名称", { exact: true }).fill("R2保留旧查询语义");
  const preview = page.waitForRequest(
    (r) => r.url().endsWith("/api/albums/preview") && r.method() === "POST",
  );
  await page.getByRole("button", { name: "预览相册规则", exact: true }).click();
  const definition = (await preview).postDataJSON().definition;
  expect(definition.version).toBe(3);
  expect(definition.query_schema_version).toBe(2);
  expect(definition.prediction_scope).toBeNull();
  await expect(page.getByText(/预览匹配 1 张/)).toBeVisible();
  await page.getByRole("button", { name: "保存相册规则", exact: true }).click();
  await expect(
    page.getByText("修改已保存。成员是动态结果，请刷新读取。", { exact: true }),
  ).toBeVisible();
});
