import { test, expect, Page } from "@playwright/test";
const auth = { Authorization: "Bearer browser-test-session" };
async function start(page: Page, base = "http://127.0.0.1:8877") {
  await page.goto(base + "/imports#token=browser-test-session");
  await expect(
    page.getByRole("heading", { name: "范围导入", exact: true }),
  ).toBeVisible();
  const libs = await (
    await page.request.get(base + "/api/libraries", { headers: auth })
  ).json();
  await page
    .getByLabel("导入图库", { exact: true })
    .selectOption(libs.items[0].library_id);
  await expect(
    page.getByLabel("选择 test-1.png", { exact: true }),
  ).toBeVisible();
}
async function preview(page: Page) {
  await page.getByLabel("选择 test-1.png", { exact: true }).check();
  await page.getByRole("button", { name: "预检所选范围", exact: true }).click();
  await expect(page).toHaveURL(/\/imports\/prepare\//);
  await expect(
    page.getByRole("heading", { name: "持久预检 · 预检完成，待解码验证" }),
  ).toBeVisible();
}
async function accept(page: Page) {
  await page
    .getByRole("button", { name: "确认导入 1 个候选文件", exact: true })
    .click();
  await page
    .getByRole("button", { name: "接受固定清单并开始", exact: true })
    .click();
  await expect(page).toHaveURL(/\/imports\/(?!prepare)[^/]+$/);
}

test("S4 formal import, fixed result, detail return, reload and history", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  await accept(page);
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  await expect(page.getByText("未计划", { exact: true })).toBeVisible();
  const batchURL = page.url();
  await page.getByLabel("结果视图").selectOption("assets");
  const image = page.getByRole("button", { name: "查看图片 1", exact: false });
  await image.click();
  await expect(
    page.getByRole("button", { name: "返回导入批次" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "返回导入批次" }).click();
  await expect(page).toHaveURL(batchURL);
  await expect(page.getByLabel("结果视图")).toHaveValue("assets");
  await expect(image).toBeFocused();
  await page.reload();
  await page.goto(batchURL + "#token=browser-test-session");
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: "导入批次历史", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "导入批次历史" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: /测试图片库 ·/ }).first(),
  ).toBeVisible();
});

test("S4 stale preview and invalid bounds cannot be accepted", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  await page.getByLabel("最小文件字节", { exact: true }).fill("100");
  await expect(
    page.getByText("选择已改变，旧预检已过时。请重新预检。"),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "确认导入 1 个候选文件", exact: true }),
  ).toBeDisabled();
  await page.getByLabel("最大文件字节（留空沿用安全上限）").fill("1");
  await expect(
    page.getByText("文件字节范围无效", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "预检所选范围", exact: true }),
  ).toBeDisabled();
  await page.getByRole("button", { name: "清空筛选", exact: true }).click();
  await page.screenshot({
    path: "test-results/s4-preview-dark.png",
    fullPage: true,
  });
  await expect(
    page.getByRole("button", { name: "确认导入 1 个候选文件", exact: true }),
  ).toBeEnabled();
});

test("S4 lost preparation response resolves after reload without storing selected paths", async ({
  page,
}) => {
  await start(page);
  let calls = 0;
  await page.route("**/api/ingest/preparations", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    calls++;
    await route.fetch();
    await route.abort();
  });
  await page.getByLabel("选择 test-1.png", { exact: true }).check();
  await page.getByRole("button", { name: "预检所选范围", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "提交结果待确认" }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.import.pending")),
  ).not.toContain("test-1.png");
  await page.reload();
  await page.goto("http://127.0.0.1:8877/imports#token=browser-test-session");
  await page.getByRole("button", { name: "查证导入操作", exact: true }).click();
  await expect(page).toHaveURL(/\/imports\/prepare\//);
  await expect(
    page.getByRole("heading", { name: "持久预检 · 预检完成，待解码验证" }),
  ).toBeVisible();
  expect(calls).toBe(1);
});

test("S4 late directory response cannot replace the selected directory; narrow keyboard layout", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 800 });
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/libraries/*/browse", async (route) => {
    const data = route.request().postDataJSON();
    if (data.relative_path === "held") {
      await held;
      await route.fulfill({
        json: {
          entries: [
            {
              name: "late.png",
              relative_path: "held/late.png",
              kind: "FILE",
              selectable: true,
            },
          ],
          next_cursor: null,
        },
      });
    } else {
      await route.fulfill({
        json: {
          entries: [
            {
              name: "held",
              relative_path: "held",
              kind: "DIRECTORY",
              selectable: true,
            },
          ],
          next_cursor: null,
        },
      });
    }
  });
  await page.reload();
  await page.goto("/imports#token=browser-test-session");
  await page
    .getByLabel("导入图库", { exact: true })
    .selectOption({ label: "测试图片库" });
  await page.getByRole("button", { name: "打开 held", exact: true }).focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("heading", { name: "目录：held", exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "上一级", exact: true }).click();
  release();
  await expect(
    page.getByRole("heading", { name: "目录：图库根目录", exact: true }),
  ).toBeVisible();
  await expect(page.getByText("late.png", { exact: true })).toHaveCount(0);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBeTruthy();
  await page.getByRole("button", { name: "切换深浅主题" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
});

async function dual(page: Page) {
  const base = "http://127.0.0.1:8881";
  const get = async (path: string) =>
    (await page.request.get(base + path, { headers: auth })).json();
  const post = async (path: string, data: object) => {
    const r = await page.request.post(base + path, {
      headers: { ...auth, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(r.ok(), await r.text()).toBeTruthy();
    return r.json();
  };
  const assets = (await get("/api/assets")).items,
    models = (await get("/api/tags/predictors")).items.slice(0, 2);
  const version = "s4_" + crypto.randomUUID().replaceAll("-", "");
  await post("/api/tags/vocabularies", {
    version,
    namespace: version,
    label_manifest_hash: models[0].label_manifest_hash,
    mappings: {},
  });
  const members = [];
  for (const model of models) {
    const p = await post("/api/tags/prediction-profiles", {
      tagger_fingerprint: model.fingerprint,
      vocabulary_pack_version: version,
      policy: {
        thresholds: { general: 0.5 },
        enabled_categories: ["general"],
        mutual_exclusions: [],
        margin: 0,
      },
    });
    members.push({ source_id: p.model_source_id, profile_id: p.profile_id });
  }
  const set = await post("/api/tags/source-sets", {
    format_version: 1,
    aggregation_version: 1,
    members,
    conflict_groups: [],
  });
  const sel = await post(`/api/tags/source-sets/${set.source_set_id}/preview`, {
    asset_ids: assets.map((a: { asset_id: string }) => a.asset_id),
  });
  const queued = await post(
    `/api/tags/source-sets/${set.source_set_id}/activate`,
    {
      selection_id: sel.selection_id,
      expected_activation_revision: sel.activation_revision,
      expected_projection_id: sel.expected_projection_id,
      confirm_partial: true,
    },
  );
  await expect
    .poll(async () => (await get("/api/jobs/" + queued.job_id)).state)
    .toBe("SUCCEEDED");
  return base;
}

test("S4 dual source intake publishes through the formal interface", async ({
  page,
}) => {
  const base = await dual(page);
  await start(page, base);
  await preview(page);
  await page.getByLabel("导入后使用当前模型打标").check();
  await expect(page.getByText("2 个来源：", { exact: false })).toBeVisible();
  await accept(page);
  await expect(page.getByText("当前可检索", { exact: true })).toBeVisible();
  await expect(page.locator(".scope-stages")).toContainText("成功1");
});

test("S4 stale source confirmation and auto processing both fail closed", async ({
  page,
}) => {
  const base = await dual(page);
  await start(page, base);
  await preview(page);
  await page.getByLabel("导入后使用当前模型打标").check();
  await page.route("**/api/ingest/options", async (route) => {
    const r = await route.fetch(),
      data = await r.json();
    data.source_context.activation_revision++;
    data.auto_process_new = true;
    await route.fulfill({ json: data });
  });
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await expect(
    page.getByText(
      "已选择的来源上下文已变化。请重新选择并确认，不会自动换源。",
    ),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "确认导入 1 个候选文件", exact: true }),
  ).toBeDisabled();
  await expect(
    page.getByText("自动处理新图已开启", { exact: false }),
  ).toBeVisible();
});

test("S4 lost batch response resolves to one durable batch and read failure stays saved", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  let writes = 0;
  await page.route("**/api/ingest/batches", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    writes++;
    await route.fetch();
    await route.abort();
  });
  await page
    .getByRole("button", { name: "确认导入 1 个候选文件", exact: true })
    .click();
  await page
    .getByRole("button", { name: "接受固定清单并开始", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "提交结果待确认" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "查证导入操作", exact: true }).click();
  await expect(page).toHaveURL(/\/imports\/(?!prepare)[^/]+$/);
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  expect(writes).toBe(1);
  await page.route("**/api/ingest/batches/*", async (route) => route.abort());
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await expect(
    page.getByText("操作已保存；请以批次状态为准。", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("状态读取失败，修改已锁定。请刷新后继续。"),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "重试本批未完成项" }),
  ).toBeDisabled();
});

test("S4 unreceived preview reconstructs only the original request after reload", async ({
  page,
}) => {
  await start(page);
  await page.route("**/api/ingest/preparations", async (route) =>
    route.abort(),
  );
  await page.getByLabel("选择 test-1.png", { exact: true }).check();
  await page.getByRole("button", { name: "预检所选范围", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "提交结果待确认" }),
  ).toBeVisible();
  await page.unroute("**/api/ingest/preparations");
  await page.reload();
  await page.goto("/imports#token=browser-test-session");
  await page.getByRole("button", { name: "查证导入操作", exact: true }).click();
  await expect(
    page.getByText(
      "尚未查到回执，不代表未提交。请以原输入重试；不要创建新请求。",
    ),
  ).toBeVisible();
  await page
    .getByLabel("导入图库", { exact: true })
    .selectOption({ label: "测试图片库" });
  await page.getByLabel("选择 test-2.png", { exact: true }).check();
  await page.getByRole("button", { name: "重试原预检", exact: true }).click();
  await expect(
    page.getByText("UNCONFIRMED_OPERATION", { exact: false }).last(),
  ).toBeVisible();
  await page.getByLabel("选择 test-2.png", { exact: true }).uncheck();
  await page.getByLabel("选择 test-1.png", { exact: true }).check();
  await page.getByRole("button", { name: "重试原预检", exact: true }).click();
  await expect(page).toHaveURL(/\/imports\/prepare\//);
});

test("S4 nonrecursive parent does not silently select child directories", async ({
  page,
}) => {
  await page.route("**/api/libraries/*/browse", async (route) =>
    route.fulfill({
      json: {
        entries: [
          {
            name: "child",
            relative_path: "child",
            kind: "DIRECTORY",
            selectable: true,
          },
          {
            name: "file.png",
            relative_path: "file.png",
            kind: "FILE",
            selectable: true,
          },
        ],
        next_cursor: null,
      },
    }),
  );
  await page.reload();
  await page.goto("/imports#token=browser-test-session");
  await page
    .getByLabel("导入图库", { exact: true })
    .selectOption({ label: "测试图片库" });
  await page
    .getByRole("button", { name: "选择当前目录（仅此层）", exact: true })
    .click();
  await expect(page.getByLabel("选择 file.png", { exact: true })).toBeChecked();
  await expect(
    page.getByLabel("选择 child", { exact: true }),
  ).not.toBeChecked();
  await page
    .getByRole("button", { name: "选择当前目录（包含子目录）", exact: true })
    .click();
  await expect(page.getByLabel("选择 child", { exact: true })).toBeChecked();
});

test("S4 another tab accepting the preparation is recovered without another batch", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  const pid = page.url().split("/").pop()!;
  const p = await (
    await page.request.get("/api/ingest/preparations/" + pid, { headers: auth })
  ).json();
  const response = await page.request.post("/api/ingest/batches", {
    headers: { ...auth, "Idempotency-Key": crypto.randomUUID() },
    data: {
      preparation_id: pid,
      expected_revision: p.revision,
      manifest_hash: p.manifest_hash,
      mode: "IMPORT_ONLY",
    },
  });
  expect(response.ok()).toBeTruthy();
  const batch = await response.json();
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await page.getByRole("button", { name: "打开已接受批次" }).click();
  await expect(page).toHaveURL(new RegExp("/imports/" + batch.batch_id + "$"));
});

test("S4 cancelled preview and failed file retry preserve successful assets", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  await page.getByRole("button", { name: "取消预检", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "持久预检 · 已取消" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "新建范围导入", exact: true }).click();
  await page
    .getByRole("button", { name: "选择当前目录（仅此层）", exact: true })
    .click();
  await page.getByRole("button", { name: "预检所选范围", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "持久预检 · 预检完成，待解码验证" }),
  ).toBeVisible();
  await page.getByRole("button", { name: /^确认导入 \d+ 个候选文件$/ }).click();
  await page
    .getByRole("button", { name: "接受固定清单并开始", exact: true })
    .click();
  await expect(page.getByText("6/7 成功路径", { exact: false })).toBeVisible();
  await page.getByLabel("文件状态", { exact: true }).selectOption("FAILED");
  await expect(page.locator(".import-items")).toContainText("broken.jpg");
  await expect(page.locator(".import-items")).not.toContainText("test-1.png");
  const bid = page.url().split("/").pop()!;
  const get = async () =>
    (
      await page.request.get("/api/ingest/batches/" + bid, { headers: auth })
    ).json();
  const before = await get();
  await page
    .getByRole("button", { name: "重试本批未完成项", exact: true })
    .click();
  await expect
    .poll(async () => {
      const b = await get();
      return b.revision > before.revision && b.state === "PARTIAL";
    })
    .toBeTruthy();
  expect((await get()).counts.unique_assets).toBe(6);
});

test("S4 explicit post-import tags and readable 200 percent layout", async ({
  page,
}) => {
  const base = await dual(page);
  await start(page, base);
  await preview(page);
  await accept(page);
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  await page
    .getByRole("button", { name: "使用当前来源处理本批成功图片", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "确认新的标签处理意图" }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "确认当前来源处理", exact: true })
    .click();
  await expect(page.getByText("当前可检索", { exact: true })).toBeVisible();
  await page.evaluate(() => {
    document.documentElement.style.zoom = "2";
  });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBeTruthy();
});

test("S4 result pagination rejects late pages after a filter switch", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  await accept(page);
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  let release: () => void = () => {};
  const hold = new Promise<void>((r) => {
    release = r;
  });
  await page.route("**/api/ingest/batches/*/items?*", async (route) => {
    const u = new URL(route.request().url());
    if (u.searchParams.has("cursor")) {
      await hold;
      return route.fulfill({
        json: {
          items: [{ relative_path: "late-old.png", state: "SUCCEEDED" }],
          next_cursor: null,
        },
      });
    }
    return route.fulfill({
      json:
        u.searchParams.get("state") === "FAILED"
          ? {
              items: [
                {
                  relative_path: "failed-now.png",
                  state: "FAILED",
                  error_code: "SYNTHETIC",
                },
              ],
              next_cursor: null,
            }
          : {
              items: [{ relative_path: "first.png", state: "SUCCEEDED" }],
              next_cursor: "page-two",
            },
    });
  });
  await page.getByRole("button", { name: "刷新项目列表", exact: true }).click();
  await page.getByRole("button", { name: "加载更多项目" }).click();
  await page.getByLabel("文件状态", { exact: true }).selectOption("FAILED");
  release();
  await expect(page.locator(".import-items")).toContainText("failed-now.png");
  await expect(page.locator(".import-items")).not.toContainText("late-old.png");
});

test("S4 review slow active reads settle and recovered initial read restores scope", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  const url = page.url();
  let delay = false;
  await page.route("**/api/ingest/preparations/*", async (route) => {
    if (
      route.request().method() !== "GET" ||
      route.request().url().includes("/items")
    )
      return route.continue();
    if (delay) {
      await new Promise((r) => setTimeout(r, 1900));
    }
    const r = await route.fetch();
    const data = await r.json();
    if (delay) data.counts.enumerated = 123;
    await route.fulfill({ json: data });
  });
  delay = true;
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await expect(page.getByText("已遍历 123", { exact: false })).toBeVisible({
    timeout: 8000,
  });
  await page.unroute("**/api/ingest/preparations/*");
  let reject = true;
  await page.route("**/api/ingest/preparations/*", async (route) => {
    if (reject && !route.request().url().includes("/items"))
      return route.abort();
    return route.continue();
  });
  await page.reload();
  await page.goto(url + "#token=browser-test-session");
  await expect(
    page.getByText("状态读取失败，修改已锁定。请刷新后继续。"),
  ).toBeVisible();
  reject = false;
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await expect(
    page.getByLabel("选择 test-1.png", { exact: true }),
  ).toBeChecked();
  await expect(
    page.getByRole("button", { name: "确认导入 1 个候选文件", exact: true }),
  ).toBeEnabled();
});

test("Daily R1 initial batch connection loss recovers with reads only", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  await accept(page);
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  const batchURL = page.url();
  let offline = true,
    reads = 0,
    writes = 0;
  await page.route("**/api/ingest/**", async (route) => {
    if (route.request().method() !== "GET") writes++;
    if (
      route.request().method() === "GET" &&
      route.request().url() ===
        batchURL.replace("/imports/", "/api/ingest/batches/")
    ) {
      reads++;
      if (offline) return route.abort();
    }
    return route.continue();
  });
  await page.goto("about:blank");
  await page.goto(batchURL + "#token=browser-test-session");
  await expect(
    page.getByText(
      "连接中断，后台状态待查询。正在自动重新读取；不会自动重发导入或打标操作。",
      { exact: true },
    ),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "重试本批未完成项" }),
  ).toHaveCount(0);
  offline = false;
  // No focus, manual refresh, or mutation: a failed first read must not strand the page.
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible({
    timeout: 10000,
  });
  expect(reads).toBeGreaterThanOrEqual(2);
  expect(writes).toBe(0);
});

test("Daily R1 source failures show per-image recovery and ignore an old job page", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  await accept(page);
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  const batchURL = page.url();
  const apiURL = batchURL.replace("/imports/", "/api/ingest/batches/");
  let job = "r1-failed-old";
  await page.route(apiURL, async (route) => {
    const data = await (await route.fetch()).json();
    data.state = "PARTIAL";
    data.tagging_state = "PARTIAL";
    data.publication_state = "PARTIAL_COVERAGE";
    data.source_names = { example: "测试来源" };
    data.source_progress = [
      {
        source_id: "example",
        job_id: job,
        state: "PARTIAL",
        succeeded_pairs: 1,
        reused_pairs: 0,
        failed_pairs: 2,
        pending_pairs: 0,
        error_code: "TAG_ITEMS_FAILED",
      },
    ];
    await route.fulfill({ json: data });
  });
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/jobs/r1-failed-*/items?*", async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.has("cursor")) {
      await held;
      return route.fulfill({
        json: {
          items: [
            {
              item_key: "old-late-item",
              state: "FAILED",
              error_code: "DISK_FULL",
            },
          ],
          next_cursor: null,
        },
      });
    }
    await route.fulfill({
      json: {
        items: [
          {
            item_key: url.pathname.includes("old")
              ? "failed-asset"
              : "current-asset",
            state: "FAILED",
            error_code: "PREDICTION_INPUT_CHANGED",
          },
        ],
        next_cursor: url.pathname.includes("old") ? "second-page" : null,
      },
    });
  });
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await expect(
    page.getByText("部分来源已可检索", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "查看失败项与原因", exact: true })
    .click();
  await expect(page.locator(".source-failures")).toContainText("failed-asset");
  await expect(page.locator(".source-failures")).toContainText(
    "重新预检并确认新版本",
  );
  await page
    .getByRole("button", { name: "更多来源失败项", exact: true })
    .click();
  job = "r1-failed-new";
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await page
    .getByRole("button", { name: "查看失败项与原因", exact: true })
    .click();
  await expect(page.locator(".source-failures")).toContainText("current-asset");
  const late = page.waitForResponse(
    (response) =>
      response.url().includes("/api/jobs/r1-failed-old/items?") &&
      response.url().includes("cursor="),
  );
  release();
  await late;
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
  await expect(page.locator(".source-failures")).toContainText("current-asset");
  await expect(page.locator(".source-failures")).not.toContainText(
    "old-late-item",
  );
  await page.setViewportSize({ width: 320, height: 800 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBeTruthy();
  await page.route("**/api/jobs/r1-failed-new/items?*", (route) =>
    route.fulfill({
      status: 401,
      json: { error: { code: "UNAUTHORIZED", message: "测试会话不可用" } },
    }),
  );
  await page
    .getByRole("button", { name: "刷新来源失败项", exact: true })
    .click();
  await expect(page.locator(".source-failures")).toContainText(
    "失败项读取失败",
  );
  await expect(page.locator(".source-failures")).toContainText(
    "旧记录不代表最新状态",
  );
  await expect(
    page.getByText("重试沿用本批固定清单和原来源", { exact: false }),
  ).toBeVisible();
});

test("Daily R1 permission failure stops polling a previously running batch", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  await accept(page);
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  const apiURL = page.url().replace("/imports/", "/api/ingest/batches/");
  let unauthorized = false,
    rejectedReads = 0;
  await page.route(apiURL, async (route) => {
    if (unauthorized) {
      rejectedReads++;
      return route.fulfill({
        status: 403,
        json: { error: { code: "FORBIDDEN", message: "测试权限不可用" } },
      });
    }
    const data = await (await route.fetch()).json();
    data.state = "RUNNING";
    data.tagging_state = "RUNNING";
    await route.fulfill({ json: data });
  });
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await expect(page.locator(".scope-stages")).toContainText("进行中");
  unauthorized = true;
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await expect(
    page.getByText("状态读取失败，修改已锁定。请刷新后继续。"),
  ).toBeVisible();
  await expect(
    page.getByText("连接中断，后台状态待查询", { exact: false }),
  ).toHaveCount(0);
  // Observe more than two normal 1.5-second polling intervals after the rejected read.
  await page.waitForTimeout(3300);
  expect(rejectedReads).toBe(1);
  await expect(
    page.getByRole("button", { name: "重试本批未完成项" }),
  ).toBeDisabled();
});

test("Daily R1 failure detail checks visibility and rejects a late closed-panel read", async ({
  page,
}) => {
  await start(page);
  await preview(page);
  await accept(page);
  await expect(page.getByText("1/1 成功路径", { exact: false })).toBeVisible();
  const batchURL = page.url();
  const apiURL = batchURL.replace("/imports/", "/api/ingest/batches/");
  const batchItems = await (
    await page.request.get(apiURL + "/items?view=assets", { headers: auth })
  ).json();
  const assetId = batchItems.items[0].asset_id;
  const assetURL = "http://127.0.0.1:8877/api/assets/" + assetId;
  const asset = await (
    await page.request.get(assetURL, { headers: auth })
  ).json();
  await page.route(apiURL, async (route) => {
    const data = await (await route.fetch()).json();
    data.state = "PARTIAL";
    data.source_progress = [
      {
        source_id: "failure-source",
        job_id: "r1-details",
        state: "PARTIAL",
        succeeded_pairs: 0,
        reused_pairs: 0,
        failed_pairs: 1,
        pending_pairs: 0,
      },
    ];
    await route.fulfill({ json: data });
  });
  await page.route("**/api/jobs/r1-details/items?*", (route) =>
    route.fulfill({
      json: {
        items: [
          {
            item_key: assetId,
            asset_id: assetId,
            state: "FAILED",
            error_code: "TAG_ITEM_FAILED",
          },
        ],
        next_cursor: null,
      },
    }),
  );
  await page.getByRole("button", { name: "刷新导入状态", exact: true }).click();
  await page
    .getByRole("button", { name: "查看失败项与原因", exact: true })
    .click();
  let mode = "hidden";
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(assetURL, async (route) => {
    if (mode === "held") await held;
    if (mode === "denied")
      return route.fulfill({
        status: 403,
        json: { error: { code: "FORBIDDEN", message: "测试图片不可读" } },
      });
    return route.fulfill({
      json: {
        ...asset,
        hidden: mode === "hidden",
        files: mode === "missing" ? [] : asset.files,
      },
    });
  });
  const open = page.getByRole("button", { name: "查看失败图片", exact: true });
  await open.click();
  await expect(
    page.getByText("该图片当前已隐藏", { exact: false }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "返回导入批次" })).toHaveCount(
    0,
  );
  mode = "missing";
  await open.click();
  await expect(
    page.getByText("该图片当前没有可用副本", { exact: false }),
  ).toBeVisible();
  mode = "denied";
  await open.click();
  await expect(page.getByText("图片无法打开", { exact: false })).toBeVisible();
  await expect(page.getByRole("button", { name: "返回导入批次" })).toHaveCount(
    0,
  );
  mode = "held";
  const requestStarted = page.waitForRequest(assetURL);
  await open.click();
  await requestStarted;
  await page.getByRole("button", { name: "收起失败项", exact: true }).click();
  const late = page.waitForResponse(assetURL);
  release();
  await late;
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
  await expect(page.getByRole("button", { name: "返回导入批次" })).toHaveCount(
    0,
  );
  mode = "valid";
  await page
    .getByRole("button", { name: "查看失败项与原因", exact: true })
    .click();
  await open.click();
  await expect(
    page.getByRole("button", { name: "返回导入批次" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "返回导入批次" }).click();
  await expect(page).toHaveURL(batchURL);
});
