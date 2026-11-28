import { test, expect, type Page } from "@playwright/test";
const base = "http://127.0.0.1:8883",
  headers = { Authorization: "Bearer browser-test-session" };
async function post(page: Page, path: string, data: object, url = base) {
  const r = await page.request.post(url + path, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBe(true);
  return r.json();
}
async function concept(page: Page, facts = true, url = base) {
  const slug = "q1_" + crypto.randomUUID().replaceAll("-", "");
  const c = await post(
    page,
    "/api/tags/concepts",
    { canonical_name: "仅人工合成概念", slug, type: "general" },
    url,
  );
  const assets = await (
    await page.request.get(url + "/api/assets", { headers })
  ).json();
  if (facts)
    await post(
      page,
      "/api/tags/corrections",
      {
        asset_id: assets.items[0].asset_id,
        target_key: { concept_id: c.concept_id },
        action: "ADD_CONFIRMED",
        expected_target_revision: 0,
      },
      url,
    );
  await expect
    .poll(async () => {
      const jobs = await (
        await page.request.get(url + "/api/jobs", { headers })
      ).json();
      return jobs.items.filter((j: { state: string }) =>
        ["QUEUED", "RUNNING"].includes(j.state),
      ).length;
    })
    .toBe(0);
  return slug;
}
test("AI02/09/10/11/20 fresh no-model album initializes confirmed projection and preserves draft through tasks", async ({
  page,
}) => {
  page.on("dialog", (dialog) => dialog.accept());
  const slug = await concept(page);
  const otherSlug = "other_" + crypto.randomUUID().replaceAll("-", "");
  await post(page, "/api/tags/concepts", {
    canonical_name: "另一个人工概念",
    slug: otherSlug,
    type: "general",
  });
  const expression = `(canonical:${slug} OR canonical:${otherSlug}) AND NOT canonical:${otherSlug}`;
  await page.goto(base + "/albums#token=browser-test-session");
  const panel = page.getByRole("region", { name: "智能相册" });
  await panel.getByLabel("相册名称", { exact: true }).fill("无模型首次使用");
  await panel.getByLabel("相册条件", { exact: true }).fill(expression);
  await panel
    .getByLabel("相册排序", { exact: true })
    .selectOption("imported_asc");
  await panel.getByLabel("包括隐藏图片", { exact: true }).check();
  await panel
    .getByLabel("相册标签范围", { exact: true })
    .selectOption("PREDICTED");
  await panel
    .getByLabel("模型来源选择", { exact: true })
    .selectOption("FIXED_SOURCES");
  await expect(
    panel.getByRole("button", { name: "准备仅人工标签索引", exact: true }),
  ).toBeEnabled();
  await panel
    .getByRole("button", { name: "准备仅人工标签索引", exact: true })
    .click();
  await expect(panel.getByText(/仅人工标签索引已就绪/)).toBeVisible();
  await expect(panel.getByLabel("相册标签范围", { exact: true })).toHaveValue(
    "PREDICTED",
  );
  await panel
    .getByRole("button", { name: "查看初始化任务", exact: true })
    .click();
  await page
    .locator("aside")
    .getByRole("button", { name: "智能相册", exact: true })
    .click();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "无模型首次使用",
  );
  await expect(panel.getByLabel("相册条件", { exact: true })).toHaveValue(
    expression,
  );
  await expect(panel.getByLabel("相册排序", { exact: true })).toHaveValue(
    "imported_asc",
  );
  await expect(panel.getByLabel("包括隐藏图片", { exact: true })).toBeChecked();
  await expect(panel.getByLabel("模型来源选择", { exact: true })).toHaveValue(
    "FIXED_SOURCES",
  );
  await expect(
    panel.getByRole("button", { name: "检查准备结果", exact: true }),
  ).toHaveCount(0);
  await page.screenshot({
    path: "../../docs/reports/M2-Q1-Initialization.png",
    fullPage: true,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: "切换深浅主题", exact: true }).click();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await panel
    .getByRole("button", { name: "重读初始化状态", exact: true })
    .focus();
  await page.keyboard.press("Tab");
  expect(await page.evaluate(() => document.activeElement?.tagName)).toBe(
    "BUTTON",
  );
  await panel
    .getByRole("button", { name: "改为仅人工标签", exact: true })
    .click();
  await panel
    .getByRole("button", { name: "预览相册规则", exact: true })
    .click();
  await expect(panel.getByText(/预览匹配 1 张/)).toBeVisible();
  await panel
    .getByRole("button", { name: "保存相册规则", exact: true })
    .click();
  await expect(panel.getByText(/修改已保存/)).toBeVisible();
  const saved = await (
    await page.request.get(base + "/api/albums", { headers })
  ).json();
  const identity = saved.items.find(
    (v: { name: string }) => v.name === "无模型首次使用",
  ).album_id;
  await page.goto(base + `/albums/${identity}#token=browser-test-session`);
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "无模型首次使用",
  );
  await panel
    .getByLabel("相册名称", { exact: true })
    .fill("已有相册的未保存草稿");
  await panel
    .getByRole("button", { name: "查看初始化任务", exact: true })
    .click();
  await page.getByRole("button", { name: "返回相册草稿", exact: true }).click();
  await expect(page).toHaveURL(base + `/albums/${identity}`);
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue(
    "已有相册的未保存草稿",
  );
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  const facts = await (
    await page.request.get(base + "/api/__fixture/initialization-facts", {
      headers,
    })
  ).json();
  for (const name of [
    "tagger_manifests",
    "tag_prediction_profiles",
    "tag_model_sources",
    "tag_source_sets",
  ])
    expect(facts[name]).toBe(0);
});
test("AI08 lost initialization receipt survives reload without persisting draft text", async ({
  page,
}) => {
  page.on("dialog", (dialog) => dialog.accept());
  const isolated = "http://127.0.0.1:8884";
  const slug = await concept(page, false, isolated); // stale/absent projection, with no auto-rebuild side effect.
  await page.goto(isolated + "/albums#token=browser-test-session");
  const panel = page.getByRole("region", { name: "智能相册" });
  await panel
    .getByLabel("相册名称", { exact: true })
    .fill("不应持久化的Q1名称");
  await panel.getByLabel("相册条件", { exact: true }).fill("canonical:" + slug);
  await expect(
    panel.getByRole("button", { name: "准备仅人工标签索引", exact: true }),
  ).toBeEnabled();
  let delivered!: () => void;
  const lost = new Promise<void>((r) => {
    delivered = r;
  });
  let firstDropped!: () => void;
  const neverReceived = new Promise<void>((r) => {
    firstDropped = r;
  });
  const keys: string[] = [];
  await page.route("**/api/tags/projections/rebuild", async (route) => {
    keys.push(route.request().headers()["idempotency-key"]);
    if (keys.length === 1) {
      await route.abort();
      firstDropped();
      return;
    }
    await route.fetch();
    await route.abort();
    delivered();
  });
  await panel
    .getByRole("button", { name: "准备仅人工标签索引", exact: true })
    .click();
  await expect(
    panel.getByRole("button", { name: "检查准备结果", exact: true }),
  ).toBeVisible();
  await neverReceived;
  await panel
    .getByRole("button", { name: "检查准备结果", exact: true })
    .click();
  await expect(panel.getByText(/尚未查到回执/)).toBeVisible();
  await panel
    .getByRole("button", { name: "按原请求重试", exact: true })
    .click();
  await lost;
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
  expect(
    await page.evaluate(() => JSON.stringify(sessionStorage)),
  ).not.toContain("不应持久化的Q1名称");
  expect(
    await page.evaluate(() => JSON.stringify(sessionStorage)),
  ).not.toContain(slug);
  await page.unroute("**/api/tags/projections/rebuild");
  await page.evaluate(() => {
    const r = JSON.parse(
      sessionStorage.getItem("pvi.confirmed-initialization")!,
    );
    r.result = { build_id: 5 };
    sessionStorage.setItem("pvi.confirmed-initialization", JSON.stringify(r));
  });
  await page.reload();
  await page.goto(isolated + "/albums#token=browser-test-session");
  await panel
    .getByRole("button", { name: "检查准备结果", exact: true })
    .click();
  await expect(
    panel.getByText(/初始化已查证提交|仅人工标签索引已就绪/).first(),
  ).toBeVisible();
  await expect(panel.getByLabel("相册名称", { exact: true })).toHaveValue("");
});

test("AI07/12/13 cancellation receipt recovers once and a fresh intent resumes preparation", async ({
  page,
}) => {
  page.on("dialog", (dialog) => dialog.accept());
  const url = "http://127.0.0.1:8884";
  await post(page, "/api/__fixture/control", { paused: true }, url);
  try {
    await post(
      page,
      "/api/tags/concepts",
      {
        canonical_name: "取消准备合成",
        slug: "cancel_" + crypto.randomUUID().replaceAll("-", ""),
        type: "general",
      },
      url,
    );
    const jobs = await (
      await page.request.get(url + "/api/jobs", { headers })
    ).json();
    for (const job of jobs.items.filter((j: { state: string }) =>
      ["QUEUED", "RUNNING"].includes(j.state),
    ))
      await post(page, `/api/jobs/${job.job_id}/cancel`, {}, url);
    await page.goto(url + "/albums#token=browser-test-session");
    const panel = page.getByRole("region", { name: "智能相册" });
    await expect(
      panel.getByRole("button", { name: "准备仅人工标签索引", exact: true }),
    ).toBeEnabled();
    await panel
      .getByRole("button", { name: "准备仅人工标签索引", exact: true })
      .click();
    await expect(
      panel.getByRole("button", { name: "取消索引准备", exact: true }),
    ).toBeVisible();
    let cancelDelivered!: () => void;
    const cancelledResponse = new Promise<void>((r) => {
      cancelDelivered = r;
    });
    await page.route("**/api/jobs/*/cancel", async (route) => {
      await route.fetch();
      await route.abort();
      cancelDelivered();
    });
    await panel
      .getByRole("button", { name: "取消索引准备", exact: true })
      .click();
    await expect(
      panel.getByRole("button", { name: "检查准备结果", exact: true }),
    ).toBeVisible();
    await cancelledResponse;
    await page.unroute("**/api/jobs/*/cancel");
    await panel
      .getByRole("button", { name: "检查准备结果", exact: true })
      .click();
    await expect(panel.getByText(/取消操作已查证/)).toBeVisible();
    await expect(
      panel.getByRole("button", { name: "准备仅人工标签索引", exact: true }),
    ).toBeEnabled();
    await panel
      .getByRole("button", { name: "准备仅人工标签索引", exact: true })
      .click();
  } finally {
    await post(page, "/api/__fixture/control", { paused: false }, url);
  }
  const init = page.getByRole("region", { name: "人工标签索引初始化" });
  await expect(init.getByText(/仅人工标签索引已就绪/)).toBeVisible();
  await page.route(
    "**/api/tags/projections/readiness?build_id=*",
    async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      data.build = null;
      await route.fulfill({ json: data });
    },
  );
  await init
    .getByRole("button", { name: "重读初始化状态", exact: true })
    .click();
  await expect(init.getByText(/构建回执关联不一致/)).toBeVisible();
  await expect(init.getByText(/仅人工标签索引已就绪/)).toHaveCount(0);
  await page.unroute("**/api/tags/projections/readiness?build_id=*");
  await init
    .getByRole("button", { name: "重读初始化状态", exact: true })
    .click();
  await expect(init.getByText(/仅人工标签索引已就绪/)).toBeVisible();
  await page.route("**/api/capabilities", async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    delete data.features["taxonomy.confirmed_initialization.v1"];
    await route.fulfill({ json: data });
  });
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(init.getByText(/当前服务未支持受控初始化/)).toBeVisible();
  await expect(
    init.getByRole("button", { name: "准备仅人工标签索引", exact: true }),
  ).toBeDisabled();
});

test("AI11/12 an observing tab retains the validated build identity across reload", async ({
  page,
}) => {
  const url = "http://127.0.0.1:8884";
  await post(page, "/api/__fixture/control", { paused: true }, url);
  try {
    await post(
      page,
      "/api/tags/concepts",
      {
        canonical_name: "观察任务",
        slug: "observed_" + crypto.randomUUID().replaceAll("-", ""),
        type: "general",
      },
      url,
    );
    const jobs = await (
      await page.request.get(url + "/api/jobs", { headers })
    ).json();
    for (const job of jobs.items.filter((j: { state: string }) =>
      ["QUEUED", "RUNNING"].includes(j.state),
    ))
      await post(page, `/api/jobs/${job.job_id}/cancel`, {}, url);
    const state = await (
      await page.request.get(url + "/api/tags/projections/readiness", {
        headers,
      })
    ).json();
    const created = await post(
      page,
      "/api/tags/projections/rebuild",
      {
        initialization_schema_version: 1,
        mode: "CONFIRMED_ONLY",
        expected_context: state.context,
        context_checksum: state.context_checksum,
      },
      url,
    );
    await page.goto(url + "/albums#token=browser-test-session");
    await expect
      .poll(async () =>
        page.evaluate(
          () =>
            JSON.parse(
              sessionStorage.getItem("pvi.confirmed-initialization") || "null",
            )?.observed?.build_id,
        ),
      )
      .toBe(created.build_id);
    await post(page, `/api/jobs/${created.job_id}/cancel`, {}, url);
    await page.reload();
    await page.goto(url + "/albums#token=browser-test-session");
    await expect(
      page
        .getByRole("region", { name: "人工标签索引初始化" })
        .getByText(/已取消/),
    ).toBeVisible();
  } finally {
    await post(page, "/api/__fixture/control", { paused: false }, url);
  }
});

test("AI07 two actual tabs share one initialization without sharing album drafts", async ({
  page,
  context,
}) => {
  const url = "http://127.0.0.1:8884";
  page.on("dialog", (d) => d.accept());
  await post(page, "/api/__fixture/control", { paused: true }, url);
  const other = await context.newPage();
  other.on("dialog", (d) => d.accept());
  try {
    await post(
      page,
      "/api/tags/concepts",
      {
        canonical_name: "并发准备",
        slug: "tabs_" + crypto.randomUUID().replaceAll("-", ""),
        type: "general",
      },
      url,
    );
    const jobs = await (
      await page.request.get(url + "/api/jobs", { headers })
    ).json();
    for (const j of jobs.items.filter((j: { state: string }) =>
      ["QUEUED", "RUNNING"].includes(j.state),
    ))
      await post(page, `/api/jobs/${j.job_id}/cancel`, {}, url);
    const before = await (
      await page.request.get(url + "/api/__fixture/initialization-facts", {
        headers,
      })
    ).json();
    await Promise.all([
      page.goto(url + "/albums#token=browser-test-session"),
      other.goto(url + "/albums#token=browser-test-session"),
    ]);
    const a = page.getByRole("region", { name: "智能相册" }),
      b = other.getByRole("region", { name: "智能相册" });
    await a.getByLabel("相册名称", { exact: true }).fill("A独立草稿");
    await b.getByLabel("相册名称", { exact: true }).fill("B独立草稿");
    await expect(
      a.getByRole("button", { name: "准备仅人工标签索引", exact: true }),
    ).toBeEnabled();
    await expect(
      b.getByRole("button", { name: "准备仅人工标签索引", exact: true }),
    ).toBeEnabled();
    let release!: () => void,
      arrived = 0;
    const barrier = new Promise<void>((r) => {
      release = r;
    });
    const gate = async (route: import("@playwright/test").Route) => {
      if (++arrived === 2) release();
      await barrier;
      const response = await route.fetch();
      await route.fulfill({ response });
    };
    await page.route("**/api/tags/projections/rebuild", gate);
    await other.route("**/api/tags/projections/rebuild", gate);
    await Promise.all([
      a
        .getByRole("button", { name: "准备仅人工标签索引", exact: true })
        .click(),
      b
        .getByRole("button", { name: "准备仅人工标签索引", exact: true })
        .click(),
    ]);
    await expect
      .poll(async () =>
        page.evaluate(
          () =>
            JSON.parse(
              sessionStorage.getItem("pvi.confirmed-initialization") || "null",
            )?.result?.job_id,
        ),
      )
      .toBeTruthy();
    const job = await page.evaluate(
      () =>
        JSON.parse(sessionStorage.getItem("pvi.confirmed-initialization")!)
          .result.job_id,
    );
    await expect
      .poll(async () =>
        other.evaluate(
          () =>
            JSON.parse(
              sessionStorage.getItem("pvi.confirmed-initialization") || "null",
            )?.result?.job_id,
        ),
      )
      .toBe(job);
    const tabA = await page.evaluate(
      () =>
        JSON.parse(sessionStorage.getItem("pvi.confirmed-initialization")!)
          .tab_id,
    );
    const tabB = await other.evaluate(
      () =>
        JSON.parse(sessionStorage.getItem("pvi.confirmed-initialization")!)
          .tab_id,
    );
    expect(tabA).not.toBe(tabB);
    const after = await (
      await page.request.get(url + "/api/__fixture/initialization-facts", {
        headers,
      })
    ).json();
    expect(after.tag_source_builds - before.tag_source_builds).toBe(1);
    await expect(a.getByLabel("相册名称", { exact: true })).toHaveValue(
      "A独立草稿",
    );
    await expect(b.getByLabel("相册名称", { exact: true })).toHaveValue(
      "B独立草稿",
    );
    await post(page, "/api/__fixture/control", { paused: false }, url);
    await expect(a.getByText(/仅人工标签索引已就绪/)).toBeVisible();
    await expect(b.getByText(/仅人工标签索引已就绪/)).toBeVisible();
  } finally {
    await post(page, "/api/__fixture/control", { paused: false }, url);
    await other.close();
  }
});
