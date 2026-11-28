import { test, expect, Page } from "@playwright/test";

const base = "http://127.0.0.1:8881",
  headers = { Authorization: "Bearer browser-test-session" };
const path = "/api/tags/corrections/v2/batch";
async function get(page: Page, p: string) {
  const r = await page.request.get(base + p, { headers });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function post(page: Page, p: string, data: object) {
  const r = await page.request.post(base + p, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data,
  });
  expect(r.ok(), await r.text()).toBeTruthy();
  return r.json();
}
async function selection(page: Page) {
  const found = await post(page, "/api/browse/assets", {});
  const ids = found.items
    .slice(0, 2)
    .map((a: { asset_id: string }) => a.asset_id);
  const pending = await post(page, "/api/asset-selections", {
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
        (await get(page, "/api/asset-selections/" + pending.selection_id))
          .state,
    )
    .toBe("READY");
  return { id: pending.selection_id as string, ids };
}
async function startGlobal(page: Page) {
  const s = await selection(page);
  const concept = await post(page, "/api/tags/concepts", {
    canonical_name: "日常批量 " + crypto.randomUUID(),
  });
  await page.goto(base + "/batch-tags/" + s.id + "#token=browser-test-session");
  await expect(
    page.getByRole("heading", { name: "批量标签纠错", exact: true, level: 2 }),
  ).toBeVisible();
  await page
    .getByRole("combobox", { name: "纠错标签", exact: true })
    .selectOption(concept.concept_id);
  await page.getByRole("button", { name: "预览批量纠错", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "确认固定纠错范围" }),
  ).toBeVisible();
  await page.getByLabel("确认仅对以上固定目标执行").check();
  return { ...s, concept };
}

test("Daily R2 GLOBAL fixed corrections persist and undo only this operation", async ({
  page,
}) => {
  const data = await startGlobal(page);
  await page
    .getByRole("button", { name: "保存本次批量纠错", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "批量纠错结果", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("成功 2 / 2；其余项目未覆盖。", { exact: true }),
  ).toBeVisible();
  for (const aid of data.ids) {
    const events = (
      await get(page, `/api/tags/corrections/v2?asset_id=${aid}`)
    ).items.filter(
      (e: { target_key: { concept_id?: string } }) =>
        e.target_key.concept_id === data.concept.concept_id,
    );
    expect(events).toHaveLength(1);
    expect(events[0].scope).toBe("GLOBAL");
  }
  const reloadURL = page.url();
  await page.reload();
  await page.goto(reloadURL + "#token=browser-test-session");
  await page.getByText("恢复已保存的批量纠错", { exact: true }).click();
  await page
    .getByRole("button", { name: /读取操作/ })
    .first()
    .click();
  await page.getByLabel("确认撤回本次仍为当前版本的成功项").check();
  await page
    .getByRole("button", { name: "撤回本次成功项", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "批量撤回结果", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("成功 2 / 2；其余项目未覆盖。", { exact: true }),
  ).toBeVisible();
});

test("Daily R2 lost batch response survives reload and resolves the original operation", async ({
  page,
}) => {
  const data = await startGlobal(page);
  let writes = 0;
  await page.route("**" + path, async (route) => {
    writes++;
    await route.fetch();
    await route.abort("failed");
  });
  await page
    .getByRole("button", { name: "保存本次批量纠错", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "提交结果待确认", exact: true }),
  ).toBeVisible();
  const old = await page.evaluate(() =>
    JSON.parse(sessionStorage.getItem("pvi.pending")!),
  );
  const reloadURL = page.url();
  await page.reload();
  await page.goto(reloadURL + "#token=browser-test-session");
  await page.getByRole("button", { name: "查证批量纠错", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "批量纠错结果", exact: true }),
  ).toBeVisible();
  expect(writes).toBe(1);
  expect(
    await page.evaluate(() => sessionStorage.getItem("pvi.pending")),
  ).toBeNull();
  await expect(
    page.getByText("操作编号：" + old.idempotency_key),
  ).toBeVisible();
  const events = (
    await get(page, `/api/tags/corrections/v2?asset_id=${data.ids[0]}`)
  ).items.filter(
    (e: { target_key: { concept_id?: string } }) =>
      e.target_key.concept_id === data.concept.concept_id,
  );
  expect(events).toHaveLength(1);
});

test("Daily R2 SOURCE offers real unmapped raw labels and preserves other sources", async ({
  page,
}) => {
  const models = (await get(page, "/api/tags/predictors")).items.slice(0, 2);
  const version = "r2" + crypto.randomUUID().replaceAll("-", "");
  await post(page, "/api/tags/vocabularies", {
    version,
    namespace: version,
    label_manifest_hash: models[0].label_manifest_hash,
    mappings: {},
  });
  const members = [];
  for (const model of models) {
    const profile = await post(page, "/api/tags/prediction-profiles", {
      tagger_fingerprint: model.fingerprint,
      vocabulary_pack_version: version,
      policy: {
        thresholds: { general: 0.5 },
        enabled_categories: ["general"],
        mutual_exclusions: [],
        margin: 0,
      },
    });
    members.push({
      source_id: profile.model_source_id,
      profile_id: profile.profile_id,
    });
  }
  const group = await post(page, "/api/tags/source-sets", {
    format_version: 1,
    aggregation_version: 1,
    members,
    conflict_groups: [],
  });
  const assets = (await get(page, "/api/assets")).items.map(
    (a: { asset_id: string }) => a.asset_id,
  );
  const preview = await post(
    page,
    `/api/tags/source-sets/${group.source_set_id}/preview`,
    { asset_ids: assets },
  );
  const queued = await post(
    page,
    `/api/tags/source-sets/${group.source_set_id}/activate`,
    {
      selection_id: preview.selection_id,
      expected_activation_revision: preview.activation_revision,
      expected_projection_id: preview.expected_projection_id,
      confirm_partial: true,
    },
  );
  await expect
    .poll(async () => (await get(page, "/api/jobs/" + queued.job_id)).state)
    .toBe("SUCCEEDED");
  const selected = await selection(page);
  await page.goto(
    base + "/batch-tags/" + selected.id + "#token=browser-test-session",
  );
  await page.getByLabel("纠错作用范围").selectOption(members[0].source_id);
  await page
    .getByLabel("模型原始标签")
    .selectOption({ label: "test_shape · general" });
  await page.getByRole("button", { name: "预览批量纠错", exact: true }).click();
  await page.getByLabel("确认仅对以上固定目标执行").check();
  await page
    .getByRole("button", { name: "保存本次批量纠错", exact: true })
    .click();
  await expect(
    page.getByText("成功 2 / 2；其余项目未覆盖。", { exact: true }),
  ).toBeVisible();
  const events = (
    await get(
      page,
      `/api/tags/corrections/v2?asset_id=${selected.ids[0]}&limit=200`,
    )
  ).items.filter(
    (e: { target_key: { namespace?: string } }) =>
      e.target_key.namespace === version,
  );
  expect(events).toHaveLength(1);
  expect(events[0].model_source_id).toBe(members[0].source_id);
  await page.setViewportSize({ width: 320, height: 800 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBeTruthy();
});
