import { test, expect } from "@playwright/test";
const base = "http://127.0.0.1:8880";
const headers = { Authorization: "Bearer browser-test-session" };
async function prepare(page: any) {
  async function get(path: string) {
    const r = await page.request.get(base + path, { headers });
    expect(r.ok()).toBeTruthy();
    return r.json();
  }
  async function post(path: string, data: object) {
    const r = await page.request.post(base + path, {
      headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
      data,
    });
    expect(r.ok(), await r.text()).toBeTruthy();
    return r.json();
  }
  const a = (await get("/api/assets")).items[0],
    m = (await get("/api/tags/predictors")).items[0];
  const ps = [];
  for (let i = 0; i < 2; i++) {
    const ns = "simple_" + crypto.randomUUID().replaceAll("-", "");
    await post("/api/tags/vocabularies", {
      version: ns,
      namespace: ns,
      label_manifest_hash: m.label_manifest_hash,
      mappings: {},
    });
    const p = await post("/api/tags/prediction-profiles", {
      tagger_fingerprint: m.fingerprint,
      vocabulary_pack_version: ns,
      policy: {
        thresholds: { general: 0.5 },
        enabled_categories: ["general"],
        mutual_exclusions: [],
        margin: 0,
      },
    });
    ps.push(p);
    const s = await post("/api/tags/predictions/preview-selection", {
      profile_id: p.profile_id,
      asset_ids: [a.asset_id],
      include_hidden: false,
    });
    const r = await post("/api/tags/prediction-runs", {
      profile_id: p.profile_id,
      selection_id: s.selection_id,
      expected_catalog_revision: s.catalog_revision,
    });
    await expect
      .poll(async () => (await get("/api/jobs/" + r.job_id)).state)
      .toBe("SUCCEEDED");
  }
  await page.goto(
    base + "/review/" + a.asset_id + "#token=browser-test-session",
  );
  const panel = page.getByRole("region", { name: "模型对比与反馈" });
  // Select right first when one new profile happens to occupy the other side.
  await panel.getByLabel("右侧模型", { exact: true }).selectOption("");
  await panel
    .getByLabel("左侧模型", { exact: true })
    .selectOption(ps[0].profile_id);
  await panel
    .getByLabel("右侧模型", { exact: true })
    .selectOption(ps[1].profile_id);
  await expect(panel.locator(".review-columns article")).toHaveCount(2);
  return { panel, a, ps, get, post };
}

test("simple candidates hide low scores; two columns and all three feedback types save and retract", async ({
  page,
}) => {
  const { panel, a, ps, get } = await prepare(page);
  const before = (await get("/api/tags/projection-state")).profile_id;
  await expect(panel.locator(".review-tag")).toHaveCount(2);
  await expect(panel.getByText("blue_sky", { exact: true })).toHaveCount(0);
  await expect(panel.getByText("test_shape", { exact: true })).toHaveCount(2);
  const left = panel.locator(".review-columns article").first();
  await left.getByRole("button", { name: /这个不对/ }).click();
  await expect(
    left.getByText("已保存：这个不对（原始分数保留）"),
  ).toBeVisible();
  await expect(
    panel
      .locator(".review-columns article")
      .last()
      .getByRole("button", { name: /这个不对/ }),
  ).toBeEnabled();
  await left.getByRole("button", { name: /撤销这个反馈/ }).click();
  await expect(left.getByRole("button", { name: /这个不对/ })).toBeEnabled();
  for (const [label, body] of [
    ["缺少标签", "明明有雨伞"],
    ["使用问题", "希望图片更大"],
  ]) {
    await panel.getByRole("button", { name: label, exact: true }).click();
    await panel.getByLabel("反馈内容").fill(body);
    await panel.getByRole("button", { name: "保存反馈", exact: true }).click();
    await expect(
      panel.locator("article.panel").getByText(body, { exact: true }),
    ).toBeVisible();
  }
  const feedback = (
    await get("/api/tags/review-feedback?asset_id=" + a.asset_id)
  ).items;
  expect(
    feedback.filter((f: any) => f.profile_ids.includes(ps[0].profile_id)),
  ).toHaveLength(2);
  await panel
    .getByRole("button", { name: "撤销文字反馈", exact: true })
    .last()
    .click();
  await expect(
    panel.getByText("使用问题 · 已撤销", { exact: true }),
  ).toBeVisible();
  expect((await get("/api/tags/projection-state")).profile_id).toBe(before);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
});

test("lost feedback response survives reload without persisting text and resolves once", async ({
  page,
}) => {
  const { panel, a, ps, get } = await prepare(page);
  await page.route(
    "**/api/tags/review-feedback",
    async (route) => {
      await route.fetch();
      await route.abort("failed");
    },
    { times: 1 },
  );
  await panel.getByLabel("反馈内容").fill("这是只提交一次的文字");
  await panel.getByRole("button", { name: "保存反馈", exact: true }).click();
  await expect(
    panel.getByRole("button", { name: "查证保存状态" }),
  ).toBeVisible();
  const pending = await page.evaluate(() =>
    sessionStorage.getItem("pvi.review.pending"),
  );
  expect(pending).not.toContain("这是只提交一次的文字");
  page.on("dialog", (dialog) => dialog.accept());
  await page.goto("about:blank");
  await page.goto(
    base + "/review/" + a.asset_id + "#token=browser-test-session",
  );
  await panel.getByRole("button", { name: "查证保存状态" }).click();
  await expect(panel.getByRole("button", { name: "查证保存状态" })).toHaveCount(
    0,
  );
  await expect(
    panel
      .locator("article.panel")
      .getByText("这是只提交一次的文字", { exact: true }),
  ).toBeVisible();
  const rows = (
    await get("/api/tags/review-feedback?asset_id=" + a.asset_id)
  ).items.filter((f: any) => f.profile_ids.includes(ps[0].profile_id));
  expect(rows).toHaveLength(1);
});

test("late image results never cross selection and a failed read is not empty candidates", async ({
  page,
}) => {
  const { panel, a, get } = await prepare(page);
  const other = (await get("/api/assets")).items.find(
    (x: any) => x.asset_id !== a.asset_id,
  );
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let sent = false;
  await page.route(
    `**/api/assets/${a.asset_id}/tag-review?**`,
    async (route) => {
      sent = true;
      const response = await route.fetch();
      await held;
      await route.fulfill({ response });
    },
  );
  await panel.getByRole("button", { name: "重新读取结果" }).click();
  await expect.poll(() => sent).toBeTruthy();
  await panel.getByLabel("对比图片").selectOption(other.asset_id);
  await expect(panel.locator(".review-image strong")).toHaveText(
    other.display_name,
  );
  release();
  await expect(panel.locator(".review-image strong")).toHaveText(
    other.display_name,
  );
  await page.route(`**/api/assets/${other.asset_id}/tag-review?**`, (route) =>
    route.fulfill({
      status: 503,
      json: {
        error: { code: "READ_FAILED", message: "synthetic unavailable" },
      },
    }),
  );
  await panel.getByRole("button", { name: "重新读取结果" }).click();
  await expect(panel.getByRole("alert")).toContainText("synthetic unavailable");
  await expect(
    panel.getByText("没有达到当前策略要求的候选，不代表图片没有内容。"),
  ).toHaveCount(0);
  await expect(
    panel.getByRole("button", { name: "保存反馈", exact: true }),
  ).toBeDisabled();
});

test("unreceived write restores context and accepts only the original text on retry", async ({
  page,
}) => {
  const { panel, a, ps, get } = await prepare(page);
  await page.route(
    "**/api/tags/review-feedback",
    (route) => route.abort("failed"),
    { times: 1 },
  );
  await panel.getByLabel("反馈内容").fill("原文必须一致");
  await panel.getByRole("button", { name: "保存反馈", exact: true }).click();
  await expect(
    panel.getByRole("button", { name: "查证保存状态" }),
  ).toBeVisible();
  page.on("dialog", (dialog) => dialog.accept());
  await page.goto("about:blank");
  await page.goto(
    base + "/review/" + a.asset_id + "#token=browser-test-session",
  );
  await panel.getByRole("button", { name: "查证保存状态" }).click();
  await expect(panel.getByRole("status")).toContainText("暂无回执");
  await panel.getByLabel("反馈内容").fill("误输的正文");
  await panel.getByRole("button", { name: "重试原操作" }).click();
  await expect(
    panel.getByRole("button", { name: "查证保存状态" }),
  ).toBeVisible();
  await panel.getByLabel("反馈内容").fill("原文必须一致");
  await panel.getByRole("button", { name: "重试原操作" }).click();
  await expect(
    panel.locator("article.panel").getByText("原文必须一致", { exact: true }),
  ).toBeVisible();
  const rows = (
    await get("/api/tags/review-feedback?asset_id=" + a.asset_id)
  ).items.filter((f: any) => f.profile_ids.includes(ps[0].profile_id));
  expect(rows).toHaveLength(1);
});

test("acknowledged feedback remains saved when result refresh fails", async ({
  page,
}) => {
  const { panel, a, get } = await prepare(page);
  let block = false;
  await page.route(
    "**/api/tags/review-feedback",
    async (route) => {
      const response = await route.fetch();
      block = true;
      await route.fulfill({ response });
    },
    { times: 1 },
  );
  await page.route(`**/api/assets/${a.asset_id}/tag-review?**`, (route) =>
    block
      ? route.fulfill({
          status: 503,
          json: {
            error: {
              code: "UNAVAILABLE",
              message: "synthetic refresh failure",
            },
          },
        })
      : route.continue(),
  );
  await panel.getByLabel("反馈内容").fill("保存成功后读取失败");
  await panel.getByRole("button", { name: "保存反馈", exact: true }).click();
  await expect(panel.getByRole("status")).toContainText("但结果刷新失败");
  await expect(panel.getByRole("button", { name: "查证保存状态" })).toHaveCount(
    0,
  );
  await expect(
    panel.getByRole("button", { name: "保存反馈", exact: true }),
  ).toBeDisabled();
  block = false;
  await panel.getByRole("button", { name: "重新读取结果" }).click();
  await expect(
    panel
      .locator("article.panel")
      .getByText("保存成功后读取失败", { exact: true }),
  ).toBeVisible();
  expect(
    (
      await get("/api/tags/review-feedback?asset_id=" + a.asset_id)
    ).items.filter((f: any) => f.message === "保存成功后读取失败"),
  ).toHaveLength(1);
});

test("pending receipt from another workbench cannot be mistaken for new review feedback", async ({
  page,
}) => {
  const { panel, a, ps, get } = await prepare(page);
  const key = crypto.randomUUID();
  const result = await page.request.post(base + "/api/tags/concepts", {
    headers: { ...headers, "Idempotency-Key": key },
    data: {
      canonical_name: "其他页面操作",
      slug: "foreign_" + key.replaceAll("-", ""),
      type: "general",
      aliases: [],
    },
  });
  expect(result.ok()).toBeTruthy();
  await page.evaluate((key) => {
    sessionStorage.removeItem("pvi.review.pending");
    sessionStorage.setItem(
      "pvi.pending",
      JSON.stringify({
        method: "POST",
        path: "/api/tags/concepts",
        idempotency_key: key,
        request_hash: "not-used-for-receipt-lookup",
      }),
    );
  }, key);
  await page.goto("about:blank");
  await page.goto(
    base + "/review/" + a.asset_id + "#token=browser-test-session",
  );
  await expect(
    panel.getByRole("button", { name: "重试原操作" }),
  ).toBeDisabled();
  await expect(
    panel.getByRole("button", { name: "保存反馈", exact: true }),
  ).toBeDisabled();
  await panel.getByRole("button", { name: "查证保存状态" }).click();
  await expect(panel.getByRole("status")).toContainText("本页未提交新的反馈");
  const rows = (
    await get("/api/tags/review-feedback?asset_id=" + a.asset_id)
  ).items.filter((f: any) => f.profile_ids.includes(ps[0].profile_id));
  expect(rows).toHaveLength(0);
});
