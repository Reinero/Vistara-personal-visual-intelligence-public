import { test, expect, type Page } from "@playwright/test";
const base = "http://127.0.0.1:8882",
  headers = { Authorization: "Bearer browser-test-session" };
const panel = (page: Page) =>
  page.getByRole("region", { name: "手动相册", exact: true });
async function post(page: Page, path: string, data: object) {
  const r = await page.request.post(base + path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function get(page: Page, path: string) {
  const r = await page.request.get(base + path, { headers });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function fixture(page: Page, data: object) {
  await post(page, "/api/__fixture/control", data);
}
async function create(page: Page, name: string) {
  return post(page, "/api/manual-albums", {
    manual_album_schema_version: 1,
    name,
  });
}
async function open(page: Page, route = "manual-albums") {
  await page.goto(base + "/" + route + "#token=browser-test-session");
  await expect(
    panel(page).getByRole("heading", {
      name: "手动相册 · 固定成员",
      exact: true,
    }),
  ).toBeVisible();
}
async function choose(page: Page, count = 2) {
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
  const ids: string[] = [];
  for (let i = 0; i < count; i++) {
    ids.push(
      (await page
        .locator(".browse-card")
        .nth(i)
        .getAttribute("data-browse-asset"))!,
    );
    await page.locator(".browse-entry > label input").nth(i).check();
  }
  await page.getByRole("button", { name: "冻结所选范围", exact: true }).click();
  await expect(
    page.getByText(new RegExp(`已冻结.*固定 ${count} 张图片`)),
  ).toBeVisible();
  const selection = page.url().split("/").pop()!;
  await page
    .getByRole("button", { name: "加入或移出手动相册", exact: true })
    .click();
  await expect(
    panel(page).getByLabel("目标手动相册", { exact: true }),
  ).toBeVisible();
  return { selection, ids };
}
async function accept(page: Page) {
  await panel(page)
    .getByRole("checkbox", { name: /确认将固定/ })
    .check();
  await panel(page)
    .getByRole("button", { name: "接受成员批次", exact: true })
    .click();
  await expect(page).toHaveURL(/\/manual-member-batches\/[^/]+$/);
}
async function done(page: Page) {
  const id = page.url().split("/").pop()!;
  await expect
    .poll(
      async () => (await get(page, "/api/manual-member-batches/" + id)).state,
    )
    .toBe("SUCCEEDED");
  await panel(page)
    .getByRole("button", { name: "刷新成员批次状态", exact: true })
    .click();
  await expect(
    panel(page).getByText(/(?:添加|移除)成员 · 处理完成/),
  ).toBeVisible();
  return get(page, "/api/manual-member-batches/" + id);
}
async function add(page: Page, albumId: string, count = 2) {
  const selected = await choose(page, count);
  await panel(page)
    .getByLabel("目标手动相册", { exact: true })
    .selectOption(albumId);
  await expect(
    panel(page).getByRole("checkbox", { name: /确认将固定/ }),
  ).toBeEnabled();
  await accept(page);
  await done(page);
  return selected;
}

test.afterEach(async ({ page }) => {
  await fixture(page, { collections: true, paused: false });
  const libraries = await get(page, "/api/libraries");
  for (const library of libraries.items) {
    if (!library.enabled) {
      await post(page, `/api/libraries/${library.library_id}/enable`, {
        expected_revision: library.revision,
      });
      // Re-enable intentionally marks files REVERIFY_REQUIRED. Restore only this synthetic fixture.
      const scan = await post(page, "/api/libraries/scan", {
        library_id: library.library_id,
        force_verify: true,
      });
      await expect
        .poll(async () => (await get(page, "/api/jobs/" + scan.job_id)).state, {
          timeout: 10000,
        })
        .toMatch(/^(SUCCEEDED|PARTIAL)$/);
    }
  }
});

test("B2.3 formal create rename no-change archive and restore preserve metadata", async ({
  page,
}) => {
  await open(page);
  await panel(page)
    .getByLabel("新手动相册名称", { exact: true })
    .fill("  手动创建与恢复  ");
  await panel(page)
    .getByRole("button", { name: "创建空手动相册", exact: true })
    .click();
  await expect(page).toHaveURL(/\/manual-albums\/[^/]+$/);
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toHaveValue("手动创建与恢复");
  const id = page.url().split("/").pop()!;
  await panel(page)
    .getByRole("button", { name: "保存相册名称", exact: true })
    .click();
  await expect(panel(page).getByRole("status").first()).toContainText(
    "请求已保存",
  );
  expect((await get(page, "/api/manual-albums/" + id)).revision).toBe(1);
  await panel(page)
    .getByLabel("手动相册名称", { exact: true })
    .fill("重命名后的手动相册");
  await panel(page)
    .getByRole("button", { name: "保存相册名称", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "重命名后的手动相册 · 手动固定成员",
      exact: true,
    }),
  ).toBeVisible();
  await panel(page)
    .getByRole("checkbox", { name: /确认归档相册/ })
    .check();
  await panel(page)
    .getByRole("button", { name: "归档手动相册", exact: true })
    .click();
  await expect(
    panel(page).getByRole("button", { name: "恢复手动相册", exact: true }),
  ).toBeEnabled();
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toBeDisabled();
  await panel(page)
    .getByRole("button", { name: "恢复手动相册", exact: true })
    .click();
  await expect(
    panel(page).getByRole("button", { name: "归档手动相册", exact: true }),
  ).toBeVisible();
});

test("B2.3 v1 fixed selection adds members and usage routes to its actual owner", async ({
  page,
}) => {
  const album = await create(page, "固定成员添加");
  const { selection, ids } = await add(page, album.album_id);
  const members = await get(
    page,
    `/api/manual-albums/${album.album_id}/members?visibility=ALL_IDENTITIES`,
  );
  expect(
    members.items.map((m: { asset_id: string }) => m.asset_id).sort(),
  ).toEqual([...ids].sort());
  await page.goto(
    base + `/browse/selections/${selection}#token=browser-test-session`,
  );
  await page.getByRole("button", { name: "打开整理批次", exact: true }).click();
  await expect(page).toHaveURL(/\/manual-member-batches\/[^/]+$/);
  expect(
    (await get(page, `/api/asset-selections/${selection}`)).usage.owner,
  ).toBe("collections.manual_members");
});

test("B2.3 keyboard ordering and persisted v2 single-member removal survive reload", async ({
  page,
}) => {
  const album = await create(page, "排序与移除");
  await add(page, album.album_id);
  await panel(page)
    .getByRole("button", { name: "返回目标手动相册", exact: true })
    .click();
  await expect(panel(page).locator(".manual-member-list > li")).toHaveCount(2);
  await expect(panel(page).locator(".manual-member-list img")).toHaveCount(2);
  let release!: () => void, reached!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  const captured = new Promise<void>((resolve) => {
    reached = resolve;
  });
  await page.route(
    `**/api/manual-albums/${album.album_id}/members?*`,
    async (route) => {
      const response = await route.fetch();
      reached();
      await held;
      await route.fulfill({ response });
    },
  );
  await panel(page)
    .getByRole("button", { name: "刷新手动相册成员", exact: true })
    .click();
  await captured;
  await expect(panel(page).locator(".manual-member-list img")).toHaveCount(0);
  release();
  await expect(panel(page).locator(".manual-member-list img")).toHaveCount(2);
  await page.unroute(`**/api/manual-albums/${album.album_id}/members?*`);
  await panel(page)
    .getByLabel("成员显示范围", { exact: true })
    .selectOption("ALL_IDENTITIES");
  await expect(panel(page).locator(".manual-member-list img")).toHaveCount(0);
  const before = await get(
    page,
    `/api/manual-albums/${album.album_id}/members?visibility=ALL_IDENTITIES`,
  );
  await panel(page)
    .getByRole("button", { name: "调整此成员顺序 1", exact: true })
    .click();
  await panel(page)
    .getByLabel("放到哪个成员之前", { exact: true })
    .selectOption("");
  await panel(page)
    .getByRole("button", { name: "保存成员顺序", exact: true })
    .click();
  await expect
    .poll(
      async () =>
        (
          await get(
            page,
            `/api/manual-albums/${album.album_id}/members?visibility=ALL_IDENTITIES`,
          )
        ).items[1].asset_id,
    )
    .toBe(before.items[0].asset_id);
  await panel(page)
    .getByRole("button", { name: "移除此成员 1", exact: true })
    .click();
  await expect(page).toHaveURL(/\/manual-albums\/[^/]+\/selection\/[^/]+$/);
  await expect(panel(page).getByText(/已冻结 · 固定 1 张/)).toBeVisible();
  const url = page.url();
  await page.reload();
  await page.goto(url + "#token=browser-test-session");
  await expect(panel(page).getByText(/已冻结 · 固定 1 张/)).toBeVisible();
  await expect(panel(page).getByLabel("成员动作", { exact: true })).toHaveValue(
    "REMOVE",
  );
  await expect(
    panel(page).getByLabel("成员动作", { exact: true }),
  ).toBeDisabled();
  await accept(page);
  await done(page);
  expect(
    (await get(page, `/api/manual-albums/${album.album_id}`)).member_count,
  ).toBe(1);
});

test("B2.3 lost create response reload recovers without persisting the name", async ({
  page,
}) => {
  const secret = "  只在内存保留的名称正文  ";
  await open(page);
  await panel(page).getByLabel("新手动相册名称", { exact: true }).fill(secret);
  await page.route("**/api/manual-albums", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    await route.fetch();
    await route.abort();
  });
  await panel(page)
    .getByRole("button", { name: "创建空手动相册", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "手动相册请求待确认",
      exact: true,
    }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => JSON.stringify(sessionStorage)),
  ).not.toContain(secret.trim());
  await page.reload();
  await open(page);
  await panel(page)
    .getByRole("button", { name: "查证手动相册操作", exact: true })
    .click();
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toHaveValue(secret.trim());
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
});

test("B2.3 NOT_FOUND rename requires precise original whitespace and one idempotency key", async ({
  page,
}) => {
  const album = await create(page, "原名称");
  await open(page, `manual-albums/${album.album_id}`);
  await panel(page)
    .getByLabel("手动相册名称", { exact: true })
    .fill("  新名称精确空格  ");
  await page.route(`**/api/manual-albums/${album.album_id}/rename`, (route) =>
    route.abort(),
  );
  await panel(page)
    .getByRole("button", { name: "保存相册名称", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "手动相册请求待确认",
      exact: true,
    }),
  ).toBeVisible();
  const key = await page.evaluate(() => sessionStorage.getItem("pvi.pending"));
  await page.unroute(`**/api/manual-albums/${album.album_id}/rename`);
  await page.reload();
  await open(page, `manual-albums/${album.album_id}`);
  await panel(page)
    .getByRole("button", { name: "查证手动相册操作", exact: true })
    .click();
  await expect(panel(page).getByRole("status").first()).toContainText(
    "尚无回执",
  );
  await panel(page)
    .getByLabel("重填精确原名称", { exact: true })
    .fill("新名称精确空格");
  await panel(page)
    .getByRole("button", { name: "重试原手动相册请求", exact: true })
    .click();
  await expect(
    panel(page).getByText("UNCONFIRMED_OPERATION", { exact: false }),
  ).toBeVisible();
  expect(await page.evaluate(() => sessionStorage.getItem("pvi.pending"))).toBe(
    key,
  );
  await panel(page)
    .getByLabel("重填精确原名称", { exact: true })
    .fill("  新名称精确空格  ");
  await panel(page)
    .getByRole("button", { name: "重试原手动相册请求", exact: true })
    .click();
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toHaveValue("新名称精确空格");
});

test("B2.3 disabled module retains metadata and queued cancellation then explicit retry", async ({
  page,
}) => {
  const album = await create(page, "停用与恢复");
  await choose(page, 1);
  await panel(page)
    .getByLabel("目标手动相册", { exact: true })
    .selectOption(album.album_id);
  await fixture(page, { paused: true });
  try {
    await accept(page);
    await expect(
      panel(page).getByText("添加成员 · 已排队", { exact: false }),
    ).toBeVisible();
    await fixture(page, { collections: false });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
      panel(page).getByText("手动相册模块已停用", { exact: false }),
    ).toBeVisible();
    // Disabling reconciles queued attempts immediately; do not click an already-disabled cancel.
    await expect(
      panel(page).getByText("添加成员 · 后续处理已取消", { exact: true }),
    ).toBeVisible();
    await expect(
      panel(page).getByRole("button", { name: "重试原剩余成员", exact: true }),
    ).toBeDisabled();
    await fixture(page, { collections: true, paused: false });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
      panel(page).getByRole("button", { name: "重试原剩余成员", exact: true }),
    ).toBeEnabled();
    await panel(page)
      .getByRole("button", { name: "重试原剩余成员", exact: true })
      .click();
    await done(page);
  } finally {
    await fixture(page, { collections: true, paused: false });
  }
});

test("B2.3 narrow keyboard controls remain usable and v2 cannot crash the v1 snapshot page", async ({
  page,
}) => {
  const album = await create(page, "窄屏审查");
  await add(page, album.album_id, 1);
  await panel(page)
    .getByRole("button", { name: "返回目标手动相册", exact: true })
    .click();
  await expect(panel(page).locator(".manual-member-list > li")).toHaveCount(1);
  await panel(page)
    .getByRole("button", { name: "移除此成员 1", exact: true })
    .click();
  await expect(page).toHaveURL(/\/selection\//);
  await expect(panel(page).getByText(/已冻结 · 固定 1 张/)).toBeVisible();
  const selectionId = page.url().split("/").pop();
  await page.setViewportSize({ width: 320, height: 850 });
  await panel(page)
    .getByRole("checkbox", { name: /确认将固定/ })
    .focus();
  await page.keyboard.press("Space");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
  await page.screenshot({
    path: "test-results/b2-3-manual-narrow.png",
    fullPage: true,
  });
  page.once("dialog", (dialog) => dialog.accept());
  await page.goto(
    base + `/browse/selections/${selectionId}#token=browser-test-session`,
  );
  await expect(
    page.getByText("SELECTION_PURPOSE_MISMATCH", { exact: false }).first(),
  ).toBeVisible();
});

test("B2.3 wrong receipt hash preserves original key and damaged metadata remains lookup-only", async ({
  page,
}) => {
  await open(page);
  await panel(page)
    .getByLabel("新手动相册名称", { exact: true })
    .fill("回执归属验证");
  await page.route("**/api/manual-albums", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const response = await route.fetch(),
      data = await response.json();
    data.operation_receipt.request_hash = "0".repeat(64);
    await route.fulfill({ json: data });
  });
  await panel(page)
    .getByRole("button", { name: "创建空手动相册", exact: true })
    .click();
  await expect(
    panel(page).getByText("MANUAL_CONTEXT_MISMATCH", { exact: false }),
  ).toBeVisible();
  const key = await page.evaluate(() => sessionStorage.getItem("pvi.pending"));
  expect(key).not.toBeNull();
  await page.evaluate(() =>
    sessionStorage.setItem("pvi.manual.pending", "{broken"),
  );
  await page.reload();
  await open(page);
  await expect(
    panel(page).getByRole("button", {
      name: "重试原手动相册请求",
      exact: true,
    }),
  ).toHaveCount(0);
  expect(await page.evaluate(() => sessionStorage.getItem("pvi.pending"))).toBe(
    key,
  );
  await panel(page)
    .getByRole("button", { name: "查证手动相册操作", exact: true })
    .click();
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toHaveValue("回执归属验证");
});

test("B2.3 stale tab rename preserves its draft until explicit refresh and save", async ({
  page,
}) => {
  const album = await create(page, "并发命名");
  await open(page, `manual-albums/${album.album_id}`);
  await panel(page)
    .getByLabel("手动相册名称", { exact: true })
    .fill("本页待核对草稿");
  await post(page, `/api/manual-albums/${album.album_id}/rename`, {
    expected_revision: album.revision,
    name: "其他标签页已保存",
  });
  await panel(page)
    .getByRole("button", { name: "保存相册名称", exact: true })
    .click();
  await expect(
    panel(page).getByText("ALBUM_REVISION_CONFLICT", { exact: false }),
  ).toBeVisible();
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toHaveValue("本页待核对草稿");
  await expect(
    panel(page).getByRole("button", { name: "保存相册名称", exact: true }),
  ).toBeDisabled();
  await panel(page)
    .getByRole("button", { name: "刷新手动相册版本", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "其他标签页已保存 · 手动固定成员",
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toHaveValue("本页待核对草稿");
  await panel(page)
    .getByRole("button", { name: "保存相册名称", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "本页待核对草稿 · 手动固定成员",
      exact: true,
    }),
  ).toBeVisible();
});

test("B2.3 lost scoped v2 cancellation restores within its manual album even when metadata is damaged", async ({
  page,
}) => {
  const album = await create(page, "取消移除准备");
  await add(page, album.album_id, 1);
  await panel(page)
    .getByRole("button", { name: "返回目标手动相册", exact: true })
    .click();
  await expect(panel(page).locator(".manual-member-list > li")).toHaveCount(1);
  await fixture(page, { paused: true });
  await panel(page)
    .getByRole("button", { name: "移除此成员 1", exact: true })
    .click();
  await expect(page).toHaveURL(/\/selection\//);
  await expect(panel(page).getByText(/准备中 · 固定/)).toBeVisible();
  const selection = page.url().split("/").pop();
  await page.route(
    `**/api/manual-albums/${album.album_id}/member-selections/${selection}/cancel`,
    async (route) => {
      await route.fetch();
      await route.abort();
    },
  );
  await panel(page)
    .getByRole("button", { name: "取消成员选择准备", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "手动相册请求待确认",
      exact: true,
    }),
  ).toBeVisible();
  await page.evaluate(() =>
    sessionStorage.setItem("pvi.manual.pending", "{broken"),
  );
  const url = page.url();
  await page.reload();
  await page.goto(url + "#token=browser-test-session");
  const originalKey = await page.evaluate(() =>
    sessionStorage.getItem("pvi.pending"),
  );
  await page.route("**/api/operations/resolve", async (route) => {
    const response = await route.fetch(),
      data = await response.json();
    data.result.selection_id = "wrong-selection-in-same-album";
    await route.fulfill({ json: data });
  });
  await panel(page)
    .getByRole("button", { name: "查证手动相册操作", exact: true })
    .click();
  await expect(
    panel(page).getByText("MANUAL_CONTEXT_MISMATCH", { exact: false }),
  ).toBeVisible();
  expect(await page.evaluate(() => sessionStorage.getItem("pvi.pending"))).toBe(
    originalKey,
  );
  await page.unroute("**/api/operations/resolve");
  await panel(page)
    .getByRole("button", { name: "查证手动相册操作", exact: true })
    .click();
  await expect(panel(page).getByText(/已取消 · 固定/)).toBeVisible();
  expect(
    (await get(page, `/api/manual-albums/${album.album_id}`)).member_count,
  ).toBe(1);
});

test("B2.3 unavailable members remain identifiable and removable without thumbnails", async ({
  page,
}) => {
  const album = await create(page, "失联成员整理");
  await add(page, album.album_id, 1);
  const library = (await get(page, "/api/libraries")).items[0];
  await post(page, `/api/libraries/${library.library_id}/disable`, {
    expected_revision: library.revision,
  });
  await open(page, `manual-albums/${album.album_id}`);
  await expect(
    panel(page).getByText("成员总量 1", { exact: false }),
  ).toBeVisible();
  await panel(page)
    .getByLabel("成员显示范围", { exact: true })
    .selectOption("ALL_IDENTITIES");
  await expect(panel(page).locator(".manual-member-list > li")).toHaveCount(1);
  await expect(panel(page).locator(".manual-member-list img")).toHaveCount(0);
  await panel(page)
    .getByRole("button", { name: "移除此成员 1", exact: true })
    .click();
  await expect(panel(page).getByText(/已冻结 · 固定 1 张/)).toBeVisible();
  await accept(page);
  await done(page);
  expect(
    (await get(page, `/api/manual-albums/${album.album_id}`)).member_count,
  ).toBe(0);
});

test("B2.3 image detail uses a durable one-image ADD and gallery v1 can explicitly REMOVE it", async ({
  page,
}) => {
  const album = await create(page, "单图入口与图库移除");
  await page.goto(base + "/browse#token=browser-test-session");
  await expect(page.locator(".browse-card")).toHaveCount(30);
  await page.locator(".browse-card").first().click();
  await page.getByRole("button", { name: "加入手动相册", exact: true }).click();
  await expect(page).toHaveURL(/\/manual-albums\/asset\//);
  await panel(page)
    .getByRole("button", { name: "准备这张图片的固定快照", exact: true })
    .click();
  await expect(page).toHaveURL(/\/manual-albums\/select\//);
  await expect(panel(page).getByText(/已冻结 · 固定 1 张/)).toBeVisible();
  await panel(page)
    .getByLabel("目标手动相册", { exact: true })
    .selectOption(album.album_id);
  await accept(page);
  await done(page);
  expect(
    (await get(page, `/api/manual-albums/${album.album_id}`)).member_count,
  ).toBe(1);
  await choose(page, 1);
  await panel(page)
    .getByLabel("目标手动相册", { exact: true })
    .selectOption(album.album_id);
  await panel(page)
    .getByLabel("成员动作", { exact: true })
    .selectOption("REMOVE");
  await accept(page);
  await done(page);
  expect(
    (await get(page, `/api/manual-albums/${album.album_id}`)).member_count,
  ).toBe(0);
});

test("B2.3 member preview reuses zoom fullscreen and Escape restores focus scroll and the album draft", async ({
  page,
}) => {
  const album = await create(page, "成员只读详情");
  await add(page, album.album_id, 2);
  await panel(page)
    .getByRole("button", { name: "返回目标手动相册", exact: true })
    .click();
  const thumb = panel(page).getByRole("button", {
    name: "查看成员图片 1",
    exact: true,
  });
  await expect(thumb).toBeVisible();
  await panel(page)
    .getByLabel("手动相册名称", { exact: true })
    .fill("预览后仍保留的名称草稿");
  await thumb.scrollIntoViewIfNeeded();
  await thumb.focus();
  const scroll = await page.evaluate(() => window.scrollY),
    url = page.url();
  await page.keyboard.press("Enter");
  await expect(
    panel(page).getByRole("button", { name: "返回手动相册", exact: true }),
  ).toBeFocused();
  await expect(
    panel(page).getByRole("button", { name: "原尺寸", exact: true }),
  ).toBeEnabled();
  await panel(page)
    .getByRole("button", { name: "原尺寸", exact: true })
    .click();
  await expect(panel(page).getByLabel("缩放比例", { exact: true })).toHaveText(
    "100%",
  );
  await panel(page)
    .getByRole("button", { name: "放大图片", exact: true })
    .click();
  await expect(panel(page).getByLabel("缩放比例", { exact: true })).toHaveText(
    "125%",
  );
  await panel(page)
    .getByRole("button", { name: "全屏查看", exact: true })
    .click();
  await expect(
    panel(page).getByRole("button", { name: "退出全屏", exact: true }),
  ).toBeVisible();
  await panel(page)
    .getByRole("button", { name: "退出全屏", exact: true })
    .click();
  await expect(
    panel(page).getByRole("button", { name: "全屏查看", exact: true }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(thumb).toBeFocused();
  await expect
    .poll(async () =>
      Math.abs((await page.evaluate(() => window.scrollY)) - scroll),
    )
    .toBeLessThan(3);
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toHaveValue("预览后仍保留的名称草稿");
  await expect(page).toHaveURL(url);
  await expect(
    panel(page).getByRole("region", { name: "收藏与备注", exact: true }),
  ).toHaveCount(0);
});

test("B2.3 an asset response delayed across album archive cannot reopen a preview", async ({
  page,
}) => {
  const album = await create(page, "详情在途归档");
  await add(page, album.album_id, 1);
  await panel(page)
    .getByRole("button", { name: "返回目标手动相册", exact: true })
    .click();
  const thumb = panel(page).getByRole("button", {
    name: "查看成员图片 1",
    exact: true,
  });
  await expect(thumb).toBeVisible();
  const members = await get(
    page,
    `/api/manual-albums/${album.album_id}/members?visibility=VISIBLE`,
  );
  const assetId = members.items[0].asset_id;
  let release!: () => void,
    reached!: () => void,
    contentReads = 0;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  const captured = new Promise<void>((resolve) => {
    reached = resolve;
  });
  page.on("request", (r) => {
    if (r.url().endsWith(`/api/assets/${assetId}/content`)) contentReads++;
  });
  await page.route(`**/api/assets/${assetId}`, async (route) => {
    const response = await route.fetch();
    reached();
    await held;
    await route.fulfill({ response });
  });
  try {
    await thumb.click();
    await captured;
    const latest = await get(page, `/api/manual-albums/${album.album_id}`);
    await post(page, `/api/manual-albums/${album.album_id}/archive`, {
      expected_revision: latest.revision,
    });
    release();
    await expect(
      panel(page).getByText("ALBUM_PREVIEW_CHANGED", { exact: false }),
    ).toBeVisible();
    await expect(
      panel(page).getByRole("button", { name: "返回手动相册", exact: true }),
    ).toHaveCount(0);
    await expect(panel(page).locator(".image-viewer")).toHaveCount(0);
    expect(contentReads).toBe(0);
    await panel(page)
      .getByRole("button", { name: "刷新手动相册版本", exact: true })
      .click();
    await expect(
      panel(page).getByRole("button", { name: "恢复手动相册", exact: true }),
    ).toBeVisible();
    await expect(
      panel(page).getByRole("button", { name: "查看成员图片 1", exact: true }),
    ).toHaveCount(0);
  } finally {
    release();
  }
});

test("B2.3 preparing cancelling and moving members never acknowledges an unrelated name draft", async ({
  page,
}) => {
  const album = await create(page, "名称草稿隔离基线");
  await add(page, album.album_id, 2);
  await panel(page)
    .getByRole("button", { name: "返回目标手动相册", exact: true })
    .click();
  const input = panel(page).getByLabel("手动相册名称", { exact: true });
  await input.fill("仍待用户保存的新名称");
  await panel(page)
    .getByRole("button", { name: "移除此成员 1", exact: true })
    .click();
  await expect(panel(page).getByText(/已冻结 · 固定 1 张/)).toBeVisible();
  await expect(input).toHaveValue("仍待用户保存的新名称");
  await panel(page)
    .getByRole("button", { name: "取消成员选择准备", exact: true })
    .click();
  await expect(panel(page).getByText(/已取消 · 固定 1 张/)).toBeVisible();
  await expect(input).toHaveValue("仍待用户保存的新名称");
  await panel(page)
    .getByRole("button", { name: "调整此成员顺序 1", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "保存成员顺序", exact: true })
    .click();
  await expect
    .poll(
      async () =>
        (await get(page, `/api/manual-albums/${album.album_id}`)).revision,
    )
    .toBe(4);
  await expect(input).toHaveValue("仍待用户保存的新名称");
  expect((await get(page, `/api/manual-albums/${album.album_id}`)).name).toBe(
    "名称草稿隔离基线",
  );
  // Await the UI receipt navigation, not only the earlier server DB commit.
  await expect(page).toHaveURL(`${base}/manual-albums/${album.album_id}`);
  const url = page.url();
  page.once("dialog", (dialog) => dialog.dismiss());
  await page.getByRole("button", { name: "浏览与整理", exact: true }).click();
  await expect(page).toHaveURL(url);
});

test("B2.3 unsaved member checkboxes require a deliberate leave decision", async ({
  page,
}) => {
  const album = await create(page, "成员勾选离开保护");
  await add(page, album.album_id, 1);
  await panel(page)
    .getByRole("button", { name: "返回目标手动相册", exact: true })
    .click();
  const member = panel(page).getByRole("checkbox", { name: /^选择成员 / });
  await member.check();
  const url = page.url();
  page.once("dialog", (dialog) => dialog.dismiss());
  await page.getByRole("button", { name: "浏览与整理", exact: true }).click();
  await expect(page).toHaveURL(url);
  await expect(member).toBeChecked();
  const latestAlbum = await get(page, `/api/manual-albums/${album.album_id}`);
  await post(page, `/api/manual-albums/${album.album_id}/rename`, {
    expected_revision: latestAlbum.revision,
    name: "其他页面更新版本",
  });
  await panel(page)
    .getByRole("button", { name: "刷新手动相册版本", exact: true })
    .click();
  await expect(
    panel(page).getByText("原勾选已因版本或资格变化过期", { exact: false }),
  ).toBeVisible();
  await expect(member).toBeChecked();
  await expect(member).toBeDisabled();
  await expect(
    panel(page).getByRole("button", { name: "准备移除勾选成员", exact: true }),
  ).toBeDisabled();
  await panel(page)
    .getByRole("button", { name: "清空成员勾选", exact: true })
    .click();
  await expect(member).toBeEnabled();
  await member.check();
  await panel(page)
    .getByRole("button", { name: "准备移除勾选成员", exact: true })
    .click();
  await expect(panel(page).getByText(/已冻结 · 固定 1 张/)).toBeVisible();
  await expect(
    panel(page).getByText("已勾选 0 项", { exact: false }),
  ).toBeVisible();
  // This exact checked intention is now persisted; leaving needs no discard prompt.
  await page.getByRole("button", { name: "浏览与整理", exact: true }).click();
  await expect(page).toHaveURL(base + "/browse");
});

test("B2.3 an unsubmitted move draft survives selection preparation cancellation and rename", async ({
  page,
}) => {
  const album = await create(page, "移动草稿隔离");
  await add(page, album.album_id, 2);
  await panel(page)
    .getByRole("button", { name: "返回目标手动相册", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "调整此成员顺序 1", exact: true })
    .click();
  await panel(page)
    .getByRole("button", { name: "移除此成员 2", exact: true })
    .click();
  await expect(panel(page).getByText(/已冻结 · 固定 1 张/)).toBeVisible();
  await expect(
    panel(page).getByLabel("放到哪个成员之前", { exact: true }),
  ).toBeVisible();
  await panel(page)
    .getByRole("button", { name: "取消成员选择准备", exact: true })
    .click();
  await expect(panel(page).getByText(/已取消 · 固定 1 张/)).toBeVisible();
  await panel(page)
    .getByLabel("手动相册名称", { exact: true })
    .fill("只提交了新名称");
  await panel(page)
    .getByRole("button", { name: "保存相册名称", exact: true })
    .click();
  await expect(
    panel(page).getByRole("heading", {
      name: "只提交了新名称 · 手动固定成员",
      exact: true,
    }),
  ).toBeVisible();
  await expect(page).toHaveURL(base + `/manual-albums/${album.album_id}`);
  await expect(
    panel(page).getByLabel("放到哪个成员之前", { exact: true }),
  ).toBeVisible();
  const url = page.url();
  page.once("dialog", (dialog) => dialog.dismiss());
  await page.getByRole("button", { name: "浏览与整理", exact: true }).click();
  await expect(page).toHaveURL(url);
  await panel(page)
    .getByRole("button", { name: "保存成员顺序", exact: true })
    .click();
  await expect
    .poll(
      async () =>
        (await get(page, `/api/manual-albums/${album.album_id}`)).revision,
    )
    .toBe(5);
  await page.getByRole("button", { name: "浏览与整理", exact: true }).click();
  await expect(page).toHaveURL(base + "/browse");
});

test("B2.3 an older visible member page cannot append after archive switches to identity diagnostics", async ({
  page,
}) => {
  const album = await create(page, "分页读取隔离");
  await add(page, album.album_id, 30);
  let release!: () => void, reached!: () => void, drained!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  const captured = new Promise<void>((resolve) => {
    reached = resolve;
  });
  const delivered = new Promise<void>((resolve) => {
    drained = resolve;
  });
  let identityReads = 0;
  await page.route(
    `**/api/manual-albums/${album.album_id}/members?*`,
    async (route) => {
      const requestUrl = new URL(route.request().url());
      const visibility = requestUrl.searchParams.get("visibility") || "VISIBLE";
      const more = requestUrl.searchParams.has("cursor");
      const response = await route.fetch({
        url:
          base +
          `/api/manual-albums/${album.album_id}/members?visibility=${visibility}&limit=50`,
      });
      const data = await response.json();
      data.items = data.items.slice(more ? 15 : 0, more ? 30 : 15);
      data.next_cursor = more ? null : "synthetic-member-next";
      if (more && visibility === "VISIBLE") {
        reached();
        await held;
        await route.fulfill({ json: data }).catch(() => {});
        drained();
      } else {
        await route.fulfill({ json: data });
        if (visibility === "ALL_IDENTITIES") identityReads++;
      }
    },
  );
  try {
    await panel(page)
      .getByRole("button", { name: "返回目标手动相册", exact: true })
      .click();
    await expect(panel(page).locator(".manual-member-list > li")).toHaveCount(
      15,
    );
    await panel(page)
      .getByRole("button", { name: "更多手动相册成员", exact: true })
      .click();
    await captured;
    const latestAlbum = await get(page, `/api/manual-albums/${album.album_id}`);
    await post(page, `/api/manual-albums/${album.album_id}/archive`, {
      expected_revision: latestAlbum.revision,
    });
    await panel(page)
      .getByRole("button", { name: "刷新手动相册版本", exact: true })
      .click();
    await expect(
      panel(page).getByRole("button", { name: "恢复手动相册", exact: true }),
    ).toBeVisible();
    await expect.poll(() => identityReads).toBeGreaterThan(0);
    await expect(panel(page).locator(".manual-member-list > li")).toHaveCount(
      15,
    );
    release();
    await delivered;
    await expect(panel(page).locator(".manual-member-list > li")).toHaveCount(
      15,
    );
    await expect(panel(page).locator(".manual-member-list img")).toHaveCount(0);
    await expect(
      panel(page).getByLabel("成员显示范围", { exact: true }),
    ).toHaveValue("ALL_IDENTITIES");
  } finally {
    release();
  }
});

test("manual controller ownership keeps directory and batch-history reads inactive on an album route", async ({
  page,
}) => {
  const album = await create(page, "控制器读取范围");
  const calls: string[] = [];
  page.on("request", (request) => {
    if (
      request.method() === "GET" &&
      /\/api\/manual-(?:albums|member-batches)\?/.test(request.url())
    )
      calls.push(request.url());
  });
  await open(page, `manual-albums/${album.album_id}`);
  await expect(
    panel(page).getByLabel("手动相册名称", { exact: true }),
  ).toHaveValue("控制器读取范围");
  await expect(
    panel(page).getByText("当前显示范围没有成员", { exact: false }),
  ).toBeVisible();
  expect(calls).toEqual([]);
  await panel(page)
    .getByRole("button", { name: "成员批次历史", exact: true })
    .click();
  await expect
    .poll(() =>
      calls.some((url) => url.includes("/api/manual-member-batches?")),
    )
    .toBe(true);
  expect(calls.some((url) => url.includes("/api/manual-albums?"))).toBe(false);
});

test("leaving the single-asset controller before its context read completes cannot publish a late selection", async ({
  page,
}) => {
  const catalog = await get(page, "/api/assets?limit=1");
  const assetId = catalog.items[0].asset_id;
  await open(page, `manual-albums/asset/${assetId}`);
  let release!: () => void,
    reached!: () => void,
    drained!: () => void,
    submissions = 0;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  const captured = new Promise<void>((resolve) => {
    reached = resolve;
  });
  const delivered = new Promise<void>((resolve) => {
    drained = resolve;
  });
  page.on("request", (request) => {
    if (
      request.method() === "POST" &&
      request.url().endsWith("/api/asset-selections")
    )
      submissions++;
  });
  await page.route("**/api/browse/assets", async (route) => {
    const response = await route.fetch();
    reached();
    await held;
    await route.fulfill({ response });
    drained();
  });
  try {
    await panel(page)
      .getByRole("button", { name: "准备这张图片的固定快照", exact: true })
      .click();
    await captured;
    await panel(page)
      .getByRole("button", { name: "手动相册列表", exact: true })
      .click();
    await expect(page).toHaveURL(base + "/manual-albums");
    release();
    await delivered;
    await page.evaluate(
      () =>
        new Promise<void>((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
        ),
    );
    await expect(
      panel(page).getByLabel("新手动相册名称", { exact: true }),
    ).toBeVisible();
    expect(submissions).toBe(0);
    expect(
      await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
    ).toBeNull();
  } finally {
    release();
  }
});
