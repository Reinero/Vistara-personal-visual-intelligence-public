import { test, expect } from "@playwright/test";
const base = "http://127.0.0.1:8880";
test("mapped prediction publishes and human correction is independently reversible", async ({
  page,
}) => {
  const headers = { Authorization: "Bearer browser-test-session" };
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
  const model = (await get("/api/tags/predictors")).items[0];
  const concept = await post("/api/tags/concepts", {
    canonical_name: "浏览器形状",
    slug: "browser_shape",
    type: "general",
    aliases: [],
  });
  await post("/api/tags/vocabularies", {
    version: "browser-mapped",
    namespace: "synthetic",
    label_manifest_hash: model.label_manifest_hash,
    mappings: { "1": concept.concept_id },
  });
  const profile = await post("/api/tags/prediction-profiles", {
    tagger_fingerprint: model.fingerprint,
    vocabulary_pack_version: "browser-mapped",
    policy: {
      thresholds: { general: 0.5 },
      enabled_categories: ["general"],
      mutual_exclusions: [],
      margin: 0,
    },
  });
  const s = await post("/api/tags/predictions/preview-selection", {
    profile_id: profile.profile_id,
    library_scope: { mode: "ALL_ENABLED", ids: [] },
  });
  const run = await post("/api/tags/prediction-runs", {
    selection_id: s.selection_id,
    profile_id: profile.profile_id,
    expected_catalog_revision: s.catalog_revision,
  });
  await expect
    .poll(async () => (await get("/api/jobs/" + run.job_id)).state)
    .toBe("SUCCEEDED");
  await page.goto(base + "/#token=browser-test-session");
  await page
    .locator("aside")
    .getByRole("button", { name: "标签工作台", exact: true })
    .click();
  const panel = page.getByRole("region", { name: "有效标签工作台" });
  await panel.getByLabel("发布草案").selectOption(profile.profile_id);
  await panel.getByRole("button", { name: "预览发布范围" }).click();
  await panel.getByRole("button", { name: "确认发布预测草案" }).click();
  await expect(panel.getByText(/投影已生效/)).toBeVisible({ timeout: 15000 });
  await panel.getByLabel("标签条件").fill("canonical:browser_shape");
  await panel.getByRole("button", { name: "应用条件并查询" }).click();
  await expect(panel.locator(".asset")).toHaveCount(6);
  await panel.locator(".asset").first().click();
  await panel
    .getByRole("button", { name: "这个标签不对：test_shape", exact: true })
    .click();
  await expect(panel.getByText(/投影已生效/)).toBeVisible({ timeout: 15000 });
  await panel.getByRole("button", { name: "应用条件并查询" }).click();
  await expect(panel.locator(".asset")).toHaveCount(5);
  await panel.getByRole("button", { name: /撤销纠错/ }).click();
  await expect(panel.getByText(/投影已生效/)).toBeVisible({ timeout: 15000 });
  await panel.getByRole("button", { name: "应用条件并查询" }).click();
  await expect(panel.locator(".asset")).toHaveCount(6);
  await panel.getByLabel("标签证据范围").selectOption("CONFIRMED");
  await panel.getByRole("button", { name: "应用条件并查询" }).click();
  await expect(panel.locator(".asset")).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBeTruthy();
});
